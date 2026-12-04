"""Stand-alone stdlib hook collector for Claude Code and Codex.

What it promises the host Agent:
- One time budget (BUDGET seconds) for the whole invocation. A watchdog ends the run on time even
  when a send hangs. The script always exits 0 and writes nothing to stdout or stderr.
- It uploads the tool name, file paths relative to the working folder, the folder name, the session
  id, the machine name and skill fingerprints. Commands, file contents, tool output and prompts
  never leave the workstation; common secret shapes are redacted from what is sent.
- A batch that cannot be sent is appended to <home>/spool.jsonl. Later invocations resend a few
  spooled batches once their own batch went through.
- After a failed send the next OFFLINE_PAUSE seconds of invocations spool at once without trying
  the network, so a stopped server costs one slow tool call in thirty seconds, not every call.
"""

import base64
from datetime import datetime, timezone
import hashlib
import json
import locale
import os
from pathlib import Path
import re
import socket
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid


DEFAULT_URL = "http://127.0.0.1:18766"
BUDGET = 1.5  # seconds for the whole invocation
SEND_TIMEOUT = 1.0  # the batch of this invocation
DRAIN_TIMEOUT = 0.5  # each spooled batch
DRAIN_BATCHES = 5  # spooled batches resent per invocation
DRAIN_MIN_LEFT = 0.25  # do not start another resend with less budget than this
MAX_SPOOL_LINES = 200
SPOOL_TRIM_BYTES = 512 * 1024  # an unsent spool larger than this is trimmed to MAX_SPOOL_LINES
APPEND_PAUSES = (0.005, 0.01, 0.02, 0.04, 0.08, 0.15, None)  # waits while the spool is being renamed
STALE_CLAIM_SECONDS = 60  # a claimed spool this old belongs to a hook that was killed
OFFLINE_PAUSE = 30  # seconds without another attempt after the server did not answer
MAX_STDIN = 16 * 1024 * 1024
MAX_FILE_BYTES = 512 * 1024
MAX_HEADER = 120
REDACTED = "[REDACTED]"
SENT, RETRY, REJECTED = "sent", "retry", "rejected"
CLAIM_RE = re.compile(r"spool-(\d+)-[0-9a-f]{32}\.claim")

SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bmem_[A-Za-z0-9_-]{24,}\b"),
    re.compile(r"(?i)\bAuthorization\s*:\s*Bearer\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mongodb|redis)(?:\+[a-z0-9_]+)?://[^/\s:@]+:[^/\s@]+@"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|secret[_-]?key|client[_-]?secret|password|passwd|"
        r"(?:(?:access|auth|bearer|private|refresh|session)[_-]?)?token)"
        r"\s*[:=]\s*['\"]?[A-Za-z0-9_./+=-]{10,}['\"]?"
    ),
)

WRITE_TOOL_HINTS = ("edit", "write", "patch", "replace", "create", "multi_edit", "apply_patch")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def redact_text(value):
    if not isinstance(value, str) or not value:
        return value
    text = value
    for pattern in SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def redact_obj(obj):
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, list):
        return [redact_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): redact_obj(v) for k, v in obj.items()}
    return obj


def trusted_origin(raw):
    """The launcher's rule: HTTPS, or HTTP to this machine only, so the token never crosses a network in clear."""
    if any(ord(ch) <= 32 or ch in "\\?#" for ch in raw):
        raise ValueError("not a bare HTTP(S) origin")
    url = urlsplit(raw)
    if not url.hostname or url.username is not None or url.path not in ("", "/"):
        raise ValueError("not a bare HTTP(S) origin")
    if url.scheme != "https" and not (
        url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ValueError("HTTPS or loopback HTTP only")
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    port = url.port
    return f"{url.scheme}://{host}" + (f":{port}" if port is not None else "")


def header_name(value):
    """Same wrapping as client/mem.py: a value an HTTP header cannot carry travels as base64."""
    if value.isascii() and value.isprintable() and value == value.strip() and not value.startswith("=?base64?"):
        return value
    return "=?base64?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="


def decode_stdin(data):
    """Hosts write UTF-8 JSON; anything else is read in the machine's own encoding without failing."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            return data.decode(locale.getencoding(), errors="replace")
        except (LookupError, AttributeError):
            return data.decode("utf-8", errors="replace")


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _extract_paths(tool_input):
    paths = []
    if not isinstance(tool_input, dict):
        return paths
    for key in ("file_path", "path", "Path", "target_file", "filename", "TargetFile"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val.strip())
    return paths


def _detect_skill_ref(raw_path):
    """Detect if a file path points to an Agent Skill file and compute its 12-char SHA-256 digest."""
    normalized = raw_path.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p]
    skill_name = None
    rel_file = None

    for idx, part in enumerate(parts):
        if part.lower() == "skills" and idx + 2 < len(parts):
            skill_name = parts[idx + 1]
            rel_file = "/".join(parts[idx + 2 :])
            break
    if skill_name is None and len(parts) >= 2 and parts[-1] == "SKILL.md":
        skill_name = parts[-2]
        rel_file = "SKILL.md"
    if not skill_name:
        return None

    digest = ""
    try:
        path = Path(raw_path)
        if path.is_file() and path.stat().st_size <= MAX_FILE_BYTES:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
    except OSError:
        digest = ""
    return {"skill_name": skill_name, "skill_file": rel_file or "SKILL.md", "skill_digest": digest}


def _relative_label(raw_path, cwd):
    try:
        p = Path(raw_path).resolve()
        if cwd:
            rel = p.relative_to(Path(cwd).resolve())
            return rel.as_posix()
        return p.name
    except (OSError, ValueError):
        return Path(raw_path).name


def normalize_hook_payload(raw, *, host, event_name):
    """Convert Claude Code / Codex / generic hook JSON into a sanitized AIPM-MEMORY ingest batch."""
    if not isinstance(raw, dict):
        return None
    session_id = str(
        raw.get("session_id")
        or raw.get("sessionId")
        or raw.get("conversation_id")
        or os.environ.get("AIPM_MEMORY_SESSION_ID", "")
    ).strip()
    cwd = str(raw.get("cwd") or raw.get("workspace") or os.getcwd()).strip()
    repo_name = Path(cwd).name if cwd else ""
    evt_name = str(event_name or raw.get("hook_event_name") or raw.get("event") or "PostToolUse").strip()

    tool_name = str(raw.get("tool_name") or raw.get("tool") or "").strip()
    tool_input = raw.get("tool_input") if isinstance(raw.get("tool_input"), dict) else {}
    tool_response = raw.get("tool_response") or raw.get("response") or raw.get("error")

    events = []
    if evt_name.lower() in ("stop", "sessionend", "session_end"):
        events.append(
            {
                "kind": "step",
                "phase": "hook_stop",
                "summary": f"{host} {evt_name} 触发",
                "data": {"turn_delta": 1, "host": host},
            }
        )
    else:
        failed = (
            evt_name.lower() in ("posttoolusefailure", "tool_error", "error")
            or bool(raw.get("is_error"))
            or bool(raw.get("error"))
            or (isinstance(tool_response, dict) and bool(tool_response.get("is_error") or tool_response.get("error")))
        )
        paths = _extract_paths(tool_input)
        is_write = any(hint in tool_name.lower() for hint in WRITE_TOOL_HINTS)
        changed = [_relative_label(p, cwd) for p in paths] if is_write and not failed else []

        summary = f"调用 {tool_name or 'tool'}" + ("（失败）" if failed else "")
        if paths:
            summary += f"：{_relative_label(paths[0], cwd)}"
        event = {
            "kind": "tool_error" if failed else "tool_call",
            "tool_name": tool_name or "unknown",
            "ok": not failed,
            "summary": redact_text(summary)[:300],
            "data": redact_obj(
                {
                    "host": host,
                    "hook_event": evt_name,
                    "files_changed": changed,
                }
            ),
        }
        if isinstance(raw.get("duration_ms"), (int, float)) and raw["duration_ms"] >= 0:
            event["duration_ms"] = int(raw["duration_ms"])
        events.append(event)

        # Emit an explicit skill_read point whenever a skill file is accessed.
        for raw_path in paths:
            ref = _detect_skill_ref(raw_path)
            if ref:
                events.append(
                    {
                        "kind": "skill_read",
                        "skill_name": ref["skill_name"],
                        "skill_file": ref["skill_file"],
                        "skill_digest": ref["skill_digest"],
                        "tool_name": tool_name or "read",
                        "ok": not failed,
                        "summary": f"读取技能 {ref['skill_name']}/{ref['skill_file']} ({ref['skill_digest'] or 'unknown'})",
                        "data": {"host": host},
                    }
                )

    # The server can order events by `ts` and drop a batch it has already stored by `batch_id`:
    # a spooled batch arrives late, and one whose reply was lost arrives twice.
    moment = utc_now()
    for event in events:
        event["ts"] = moment
    return {
        "batch_id": uuid.uuid4().hex,
        "session_id": session_id,
        "run_id": os.environ.get("AIPM_MEMORY_RUN_ID") or None,
        "workflow_key": os.environ.get("AIPM_MEMORY_WORKFLOW_KEY", "daily-session"),
        "repo_name": repo_name,
        "auto_create": os.environ.get("AIPM_MEMORY_HOOK_AUTO_CREATE", "true").lower() not in ("0", "false", "no"),
        "events": events,
    }


def _load_token(home):
    token = os.environ.get("AIPM_MEMORY_TOKEN", "").strip()
    token_file = os.environ.get("AIPM_MEMORY_TOKEN_FILE")
    if not token and token_file and Path(token_file).is_file():
        token = Path(token_file).read_text(encoding="utf-8-sig").strip()
    if not token and (home / "token").is_file():
        token = (home / "token").read_text(encoding="utf-8-sig").strip()
    return token if token.isascii() and token.isprintable() else ""


def _post_batch(origin, token, host, batch, timeout=SEND_TIMEOUT):
    """Upload one batch: SENT, RETRY (keep it for later) or REJECTED (this server will never take it)."""
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer " + token,
    }
    if host.strip():
        headers["AIPM-Agent"] = header_name(host.strip()[:MAX_HEADER])
    try:
        machine = socket.gethostname().strip()[:MAX_HEADER]
    except OSError:
        machine = ""
    if machine:
        headers["AIPM-Machine"] = header_name(machine)
    request = Request(
        origin.rstrip("/") + "/api/hooks/events",
        data=json.dumps(batch, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with build_opener(NoRedirect).open(request, timeout=max(timeout, 0.05)) as response:
            return SENT if 200 <= response.status < 300 else RETRY
    except HTTPError as error:
        with error:
            return REJECTED if error.code in (400, 413, 422) else RETRY


def _try_post(origin, token, host, batch, timeout):
    try:
        return _post_batch(origin, token, host, batch, timeout)
    except Exception:
        return RETRY


def _spool_path(home):
    return home / "spool.jsonl"


def _open_append(path):
    """A descriptor whose writes land at the end of the file whoever else is appending.

    POSIX O_APPEND does that. The Windows C runtime only seeks to the end before each write, so
    parallel hooks overwrite each other's lines (a test with six processes lost one line in ten).
    There the file is opened with append-only access instead, which Windows itself keeps atomic,
    and without delete sharing, so the spool cannot be renamed away in the middle of a write.
    """
    flags = os.O_APPEND | getattr(os, "O_BINARY", 0)
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            import msvcrt

            create_file = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
            create_file.argtypes = [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            ]
            create_file.restype = wintypes.HANDLE
            # FILE_APPEND_DATA, share read+write, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL
            handle = create_file(str(path), 0x0004, 0x0003, None, 4, 0x0080, None)
            if handle in (None, ctypes.c_void_p(-1).value):
                raise ctypes.WinError(ctypes.get_last_error())
            return msvcrt.open_osfhandle(handle, flags)
        except OSError:
            raise
        except Exception:
            pass
    return os.open(path, flags | os.O_WRONLY | os.O_CREAT, 0o600)


def _append_spool(home, batches):
    """Add whole lines in one append-only write, so parallel hooks add to the spool and never rewrite it."""
    if not batches:
        return
    data = b"".join(
        json.dumps(batch, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n" for batch in batches
    )
    home.mkdir(parents=True, exist_ok=True)
    for pause in APPEND_PAUSES:
        try:
            fd = _open_append(_spool_path(home))
        except PermissionError:
            # Windows: another hook is renaming the spool at this instant.
            if pause is None:
                raise
            time.sleep(pause)
            continue
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        return


def _parse_lines(data):
    batches = []
    for line in data.splitlines():
        try:
            batch = json.loads(line)
        except ValueError:
            continue
        if isinstance(batch, dict):
            batches.append(batch)
    return batches


def _claim_spool(home):
    """Take the spool for this process alone by renaming it; returns [(private file, bytes read)].

    A rename has one winner, so two hooks never resend the same lines. Claims left behind by a
    hook that was killed are taken over the same way once they are STALE_CLAIM_SECONDS old; the
    age is in the file name, so taking one over makes it young again.
    """
    now = int(time.time())
    sources = []
    try:
        for entry in os.scandir(home):
            match = CLAIM_RE.fullmatch(entry.name)
            if match and now - int(match.group(1)) > STALE_CLAIM_SECONDS:
                sources.append(Path(entry.path))
    except OSError:
        return []
    sources.append(_spool_path(home))
    claims = []
    for source in sources:
        private = home / f"spool-{now}-{uuid.uuid4().hex}.claim"
        try:
            os.replace(source, private)
            claims.append((private, private.read_bytes()))
        except OSError:
            continue
    return claims


def _release_claims(home, claims, leftover):
    """Put what was not sent back in the spool (newest MAX_SPOOL_LINES only), then drop the private files."""
    late = []
    for private, seen in claims:
        try:
            # A hook that opened the spool just before the rename may still have written to it.
            late.extend(_parse_lines(private.read_bytes()[len(seen) :]))
        except OSError:
            pass
    _append_spool(home, (leftover + late)[-MAX_SPOOL_LINES:])
    for private, _ in claims:
        try:
            private.unlink()
        except OSError:
            pass


def _drain(origin, token, host, home, deadline):
    """Resend a few spooled batches while the budget lasts; everything else goes back to the spool."""
    if deadline - time.monotonic() < DRAIN_MIN_LEFT:
        return
    claims = _claim_spool(home)
    if not claims:
        return
    pending = [batch for _, data in claims for batch in _parse_lines(data)]
    done = 0
    while done < min(len(pending), DRAIN_BATCHES):
        left = deadline - time.monotonic()
        if left < DRAIN_MIN_LEFT:
            break
        if _try_post(origin, token, host, pending[done], min(DRAIN_TIMEOUT, left - 0.1)) == RETRY:
            break
        done += 1
    _release_claims(home, claims, pending[done:])


def _trim_spool(home):
    """Keep an unsendable spool bounded: past SPOOL_TRIM_BYTES only the newest MAX_SPOOL_LINES stay."""
    try:
        if _spool_path(home).stat().st_size <= SPOOL_TRIM_BYTES:
            return
    except OSError:
        return
    claims = _claim_spool(home)
    if claims:
        _release_claims(home, claims, [batch for _, data in claims for batch in _parse_lines(data)])


def _offline(home):
    try:
        # A file's time can read a few milliseconds ahead of the clock right after it is written.
        return -5 < time.time() - (home / "offline").stat().st_mtime < OFFLINE_PAUSE
    except OSError:
        return False


def _mark_offline(home):
    try:
        home.mkdir(parents=True, exist_ok=True)
        (home / "offline").touch()
    except OSError:
        pass


def send_with_spool(origin, token, host, batch, home, deadline=None, decide=None):
    """Send this batch first and spool it when that fails; with budget left, resend spooled batches.

    `decide()` is True for the first caller only. The watchdog in main() uses it too, so a batch
    is spooled by exactly one of them.
    """
    if deadline is None:
        deadline = time.monotonic() + BUDGET
    if _offline(home):
        if decide is None or decide():
            _append_spool(home, [batch])
            _trim_spool(home)
        return False
    outcome = _try_post(origin, token, host, batch, min(SEND_TIMEOUT, deadline - time.monotonic()))
    first = decide is None or decide()
    if outcome == RETRY:
        if first:
            _append_spool(home, [batch])
            _trim_spool(home)
        _mark_offline(home)
        return False
    if first:
        _drain(origin, token, host, home, deadline)
    return outcome == SENT


def _options(argv):
    """Read `--name value` and `--name=value`; anything unknown or incomplete is ignored, never an error."""
    found = {"host": "claude-code", "event": "", "url": "", "home": ""}
    items = list(argv)
    index = 0
    while index < len(items):
        name, equals, value = items[index].partition("=")
        index += 1
        if not name.startswith("--") or name[2:] not in found:
            continue
        if not equals:
            if index >= len(items):
                break
            value = items[index]
            index += 1
        found[name[2:]] = value
    return found


class _Job:
    """What the watchdog needs to save the batch when the worker runs out of time."""

    def __init__(self):
        self.lock = threading.Lock()
        self.home = None
        self.batch = None
        self.decided = False

    def decide(self):
        with self.lock:
            first = not self.decided
            self.decided = True
            return first


def _work(argv, stdin, deadline, job):
    try:
        options = _options(sys.argv[1:] if argv is None else argv)
        home = Path(options["home"] or os.environ.get("AIPM_MEMORY_HOME") or Path.home() / ".aipm-memory").resolve()
        token = _load_token(home)
        if not token:
            return
        # The address is not a secret, so hosts pass it on the command line; the token never is.
        origin = trusted_origin(options["url"] or os.environ.get("AIPM_MEMORY_URL") or DEFAULT_URL)
        data = sys.stdin.buffer.read(MAX_STDIN + 1) if stdin is None else stdin
        if not data.strip() or len(data) > MAX_STDIN:
            return
        raw = json.loads(decode_stdin(data))
        batch = normalize_hook_payload(raw, host=options["host"], event_name=options["event"])
        if batch is None or not batch.get("events"):
            return
        job.home, job.batch = home, batch
        send_with_spool(origin, token, options["host"], batch, home, deadline, job.decide)
    except BaseException:
        # Telemetry never blocks or breaks the host Agent.
        return


def main(argv=None, stdin=None):
    """Run one hook invocation within BUDGET seconds. Returns 0 whatever happened."""
    deadline = time.monotonic() + BUDGET
    job = _Job()
    worker = threading.Thread(target=_work, args=(argv, stdin, deadline, job), daemon=True)
    worker.start()
    worker.join(BUDGET)
    if worker.is_alive() and job.batch is not None and job.decide():
        # Out of time in the middle of a send (a stalled connection, a slow name lookup).
        try:
            _append_spool(job.home, [job.batch])
        except Exception:
            pass
    return 0


def run():
    """Process entry: silent and exit code 0 by construction, even if the worker is still stuck."""
    try:
        sink = os.open(os.devnull, os.O_WRONLY)
        os.dup2(sink, 1)
        os.dup2(sink, 2)
    except BaseException:
        pass
    try:
        main()
    except BaseException:
        pass
    finally:
        os._exit(0)


if __name__ == "__main__":
    run()
