"""Install and run AIPM-MEMORY's stdlib MCP client and local hook collector with verified cold updates."""

import argparse
import ast
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import runpy
import sys
import tempfile
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener


DEFAULT_URL = "http://127.0.0.1:18766"
VERSION_RE = re.compile(r"(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}")
DIGEST_RE = re.compile("[a-f0-9]{64}")
MAX_PAYLOAD = 1024 * 1024
UPDATE_ERRORS = (OSError, ValueError, SyntaxError, http.client.HTTPException)
WINDOWS = os.name == "nt"
# Seconds to wait between attempts when Windows refuses a rename (about a second and a half in all).
RENAME_PAUSES = (0.02, 0.05, 0.1, 0.2, 0.4, 0.8)
# Hook commands are pasted into host settings and run by a shell, so only plain origins are printed.
SHELL_SAFE_ORIGIN = re.compile(r"https?://[A-Za-z0-9.:\[\]-]+")
HOOK_EVENTS = {"claude-code": ("PostToolUse", "PostToolUseFailure", "Stop")}
DEFAULT_HOOK_EVENTS = ("PostToolUse", "Stop")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def trusted_origin(raw):
    if any(ord(ch) <= 32 or ch in "\\?#" for ch in raw):
        raise ValueError("AIPM_MEMORY_URL must be a bare HTTP(S) origin")
    url = urlsplit(raw)
    if not url.hostname or url.username is not None or url.path not in ("", "/"):
        raise ValueError("AIPM_MEMORY_URL must contain only the scheme, host and optional port")
    if url.scheme != "https" and not (
        url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
    ):
        raise ValueError("Use HTTPS or a loopback HTTP origin for AIPM-MEMORY client releases")
    host = f"[{url.hostname}]" if ":" in url.hostname else url.hostname
    port = url.port
    return f"{url.scheme}://{host}" + (f":{port}" if port is not None else "")


def download(url, limit):
    with build_opener(NoRedirect).open(url, timeout=3) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError("Release response exceeds its size limit")
    return data


def version_key(version):
    return tuple(map(int, version.split(".")))


def patiently(rename, settled=None):
    """Run a rename, replace or unlink, waiting out the moment Windows denies it.

    Windows refuses to move or delete a file while another process has it open: a racing installer,
    a running hook, or a virus scanner or indexer reading a file that was just written. `settled`
    says the outcome no longer depends on this call, so its error is passed on at once.
    """
    for pause in RENAME_PAUSES:
        try:
            return rename()
        except PermissionError:
            if not WINDOWS or (settled is not None and settled()):
                raise
            time.sleep(pause)
    return rename()


def verify(data, version, digest):
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("Client SHA-256 mismatch")
    module = ast.parse(data, filename="mem.py")
    versions = [
        node.value.value
        for node in module.body
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "VERSION" for t in node.targets)
        and isinstance(node.value, ast.Constant)
    ]
    if versions != [version]:
        raise ValueError("Client VERSION differs from manifest")
    compile(module, "mem.py", "exec")


def cached_file(directory):
    files = list(directory.glob("*.py"))
    if len(files) != 1 or not DIGEST_RE.fullmatch(files[0].stem):
        raise ValueError("Invalid cached release")
    script = files[0]
    if script.stat().st_size > MAX_PAYLOAD:
        raise ValueError("Invalid cached payload size")
    verify(script.read_bytes(), directory.name, script.stem)
    return script


def latest_cached(cache):
    releases = (p for p in cache.iterdir() if p.is_dir() and VERSION_RE.fullmatch(p.name))
    for directory in sorted(releases, key=lambda p: version_key(p.name), reverse=True):
        try:
            return cached_file(directory)
        except UPDATE_ERRORS:
            print(f"aipm-mem: ignoring damaged cached release {directory.name}", file=sys.stderr)
    return None


def read_manifest(origin):
    manifest = json.loads(download(origin + "/client/manifest.json", 4096))
    if not isinstance(manifest, dict):
        raise ValueError("Invalid release manifest")
    version = manifest.get("version")
    digest = manifest.get("sha256")
    size = manifest.get("size")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        raise ValueError("Invalid release version")
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise ValueError("Invalid release digest")
    if type(size) is not int or not 0 < size <= MAX_PAYLOAD:
        raise ValueError("Invalid release size")
    if manifest.get("path") != f"/client/releases/{digest}/mem.py":
        raise ValueError("Invalid release path")
    return manifest


def update(origin, cache, current, manifest):
    version, digest, size, path = (manifest[key] for key in ("version", "sha256", "size", "path"))
    if current is not None:
        previous = current.parent.name
        if version_key(version) < version_key(previous):
            raise ValueError(f"Server advertised older release {version}")
        if version == previous:
            if current.stem != digest or current.stat().st_size != size:
                raise ValueError(f"Server changed existing release {version}")
            return current

    data = download(origin + path, size)
    if len(data) != size:
        raise ValueError("Incomplete client release")
    verify(data, version, digest)
    destination = cache / version
    with tempfile.TemporaryDirectory(dir=cache, ignore_cleanup_errors=True) as scratch:
        staged = Path(scratch) / "release"
        staged.mkdir()
        (staged / f"{digest}.py").write_bytes(data)
        try:
            # A nonempty version directory cannot be replaced by a racing installer.
            patiently(lambda: os.rename(staged, destination), destination.is_dir)
        except OSError:
            if not destination.is_dir():
                raise
            existing = list(destination.glob("*.py"))
            target = destination / f"{digest}.py"
            if existing != [target]:
                raise ValueError(f"Conflicting release {version}")
            try:
                cached_file(destination)
            except UPDATE_ERRORS:
                patiently(lambda: os.replace(staged / target.name, target))
    return destination / f"{digest}.py"


def _atomic_write(home, filename, payload):
    home.mkdir(parents=True, exist_ok=True)
    target = home / filename
    with tempfile.TemporaryDirectory(dir=home, ignore_cleanup_errors=True) as scratch:
        pending = Path(scratch) / filename
        pending.write_bytes(payload)
        patiently(lambda: os.replace(pending, target))
    return target


def sync_hook(origin, home, manifest):
    """Make <home>/hook.py exactly the file this server publishes, or raise and leave it untouched.

    The only source is the server, checked against the manifest's hash: a hook.py that happens to
    lie next to the launcher or in <home> is never taken as the installed one.
    """
    digest = manifest.get("hook_sha256")
    size = manifest.get("hook_size")
    if digest is None and size is None:
        raise ValueError("this server does not publish hook.py")
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise ValueError("Invalid hook digest")
    if type(size) is not int or not 0 < size <= MAX_PAYLOAD:
        raise ValueError("Invalid hook size")
    target = home / "hook.py"
    try:
        if target.stat().st_size == size and hashlib.sha256(target.read_bytes()).hexdigest() == digest:
            return target
    except OSError:
        pass
    data = download(origin + "/client/hook.py", size)
    if len(data) != size or hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("hook.py differs from the manifest")
    compile(ast.parse(data, filename="hook.py"), "hook.py", "exec")
    return _atomic_write(home, "hook.py", data)


def select_release(origin, home):
    """Pick the verified client to run and bring hook.py up to date in the same pass.

    Returns (client script, None), or (client script, why hook.py could not be verified).
    """
    cache = home / "releases" / hashlib.sha256(origin.encode()).hexdigest()
    cache.mkdir(parents=True, exist_ok=True)
    current = latest_cached(cache)
    manifest = None
    try:
        manifest = read_manifest(origin)
        script = update(origin, cache, current, manifest)
    except UPDATE_ERRORS as error:
        if current is None:
            raise ValueError(f"No verified client is available ({error})") from error
        print(f"aipm-mem: using cached {current.parent.name} ({error})", file=sys.stderr)
        script = current
        if manifest is None:
            return script, f"release manifest unavailable: {error}"
    try:
        sync_hook(origin, home, manifest)
    except UPDATE_ERRORS as error:
        return script, str(error)
    return script, None


def install_launcher(home):
    source = Path(__file__).resolve()
    target = home / "launcher.py"
    if source != target.resolve():
        _atomic_write(home, "launcher.py", source.read_bytes())
    return target


def hook_config(home, origin, host="claude-code"):
    """Hook settings whose commands name the server and the installed hook.py by absolute path.

    Forward slashes and double quotes read the same in cmd, PowerShell and Git Bash, which leave
    `%USERPROFILE%` or `$env:USERPROFILE` unexpanded depending on which one runs the command.
    """
    if not SHELL_SAFE_ORIGIN.fullmatch(origin) or not re.fullmatch("[A-Za-z0-9_.-]+", host):
        raise ValueError("The server address or host name cannot be written into a shell command")
    script = (home / "hook.py").as_posix()
    if any(ch in script for ch in '"$`%'):
        raise ValueError("The install folder has characters a shell would rewrite; choose another AIPM_MEMORY_HOME")
    command = f'python "{script}" --url {origin}'
    if home != (Path.home() / ".aipm-memory").resolve():
        # The hook finds its token and spool in <home>; a host does not pass AIPM_MEMORY_HOME on.
        command += f' --home "{home.as_posix()}"'
    return {
        "hooks": {
            event: [
                {
                    "matcher": "",
                    "hooks": [{"type": "command", "command": f"{command} --host {host} --event {event}"}],
                }
            ]
            for event in HOOK_EVENTS.get(host, DEFAULT_HOOK_EVENTS)
        }
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=["mcp", "install", "version", "hook-config"],
        default="mcp",
        nargs="?",
    )
    parser.add_argument("--hook", action="store_true", help="install: fail unless hook.py was installed and verified")
    parser.add_argument("--host", default="claude-code", help="hook-config: claude-code (default) or codex")
    args = parser.parse_args(argv)
    home = Path(os.environ.get("AIPM_MEMORY_HOME") or Path.home() / ".aipm-memory").resolve()
    origin = trusted_origin(os.environ.get("AIPM_MEMORY_URL", DEFAULT_URL))
    hook_file = home / "hook.py"
    if args.command == "hook-config":
        if not hook_file.is_file():
            raise ValueError(f"{hook_file} is not installed; run `launcher.py install --hook` first")
        print(json.dumps(hook_config(home, origin, args.host), ensure_ascii=False, indent=2))
        return 0
    script, hook_problem = select_release(origin, home)
    if args.command == "install":
        print(install_launcher(home))
        if hook_problem is None:
            print(f"aipm-mem: hook.py installed and verified: {hook_file}", file=sys.stderr)
        else:
            state = "is present but was NOT verified" if hook_file.exists() else "was NOT installed"
            print(
                f"aipm-mem: hook.py {state} ({hook_problem}). "
                "The MCP client is installed; the optional hook is not ready.",
                file=sys.stderr,
            )
            if args.hook:
                return 1
    elif args.command == "version":
        print(script.parent.name)
    else:
        if hook_problem is not None and hook_file.exists():
            print(f"aipm-mem: hook.py was not verified ({hook_problem})", file=sys.stderr)
        os.environ["AIPM_MEMORY_URL"] = origin
        runpy.run_path(str(script), run_name="__main__")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except UPDATE_ERRORS as exc:
        print(f"aipm-mem: {exc}", file=sys.stderr)
        sys.exit(1)
