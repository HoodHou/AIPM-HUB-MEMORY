"""The member-side files (launcher, hook) against local fake servers. No database, no app."""

import ast
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from client import hook, launcher, mem
from memory import releases


ROOT = Path(__file__).resolve().parents[1]
CLIENT = ROOT / "client"
MEM_BYTES = (CLIENT / "mem.py").read_bytes()
SERVED_HOOK = b'"""A hook the test server publishes."""\nMARK = 1\n'
TS_RE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z")


class Server:
    """Serves `files` on GET; records every POST and answers it with `status(nth)` after `delay` seconds."""

    def __init__(self, files=None, status=lambda nth: 200, delay=0.0):
        self.files = dict(files or {})
        self.received = []
        self.lock = threading.Lock()
        self.release = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                data = outer.files.get(self.path)
                self.send_response(404 if data is None else 200)
                self.send_header("Content-Length", str(len(data or b"")))
                self.end_headers()
                self.wfile.write(data or b"")

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                with outer.lock:
                    outer.received.append((self.headers, json.loads(body)))
                    nth = len(outer.received)
                if delay:
                    outer.release.wait(delay)
                try:
                    self.send_response(status(nth))
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"{}")
                except OSError:
                    pass

            def log_message(self, *_args):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.origin = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def bodies(self):
        with self.lock:
            return [body for _, body in self.received]

    def close(self):
        self.release.set()
        self.httpd.shutdown()
        self.httpd.server_close()


def release_files(hook_bytes=SERVED_HOOK, served_hook=None):
    """What a server publishes: manifest, client and (unless hook_bytes is None) the hook."""
    digest = hashlib.sha256(MEM_BYTES).hexdigest()
    manifest = {
        "version": mem.VERSION,
        "path": f"/client/releases/{digest}/mem.py",
        "sha256": digest,
        "size": len(MEM_BYTES),
    }
    files = {manifest["path"]: MEM_BYTES}
    if hook_bytes is not None:
        manifest["hook_sha256"] = hashlib.sha256(hook_bytes).hexdigest()
        manifest["hook_size"] = len(hook_bytes)
        files["/client/hook.py"] = hook_bytes if served_hook is None else served_hook
    files["/client/manifest.json"] = json.dumps(manifest).encode()
    return files


def flaky(real, failures=2):
    """`real`, except that the first `failures` calls are refused the way Windows refuses a held file."""
    calls = []

    def call(*args, **kwargs):
        calls.append(args)
        if len(calls) <= failures:
            raise PermissionError(13, "The process cannot access the file because it is being used")
        return real(*args, **kwargs)

    call.calls = calls
    return call


def tool_payload(folder, name="a.py", **extra):
    payload = {
        "session_id": "sess-1",
        "cwd": str(folder),
        "tool_name": "Edit",
        "tool_input": {"file_path": str(Path(folder) / name)},
    }
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def spool_lines(home):
    path = home / "spool.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def write_spool(home, count):
    batches = [{"batch_id": f"old-{index:03d}", "events": [{"kind": "note"}]} for index in range(count)]
    hook._append_spool(home, batches)
    return [batch["batch_id"] for batch in batches]


def run_hook(args, stdin, env=None, script=CLIENT / "hook.py"):
    """Run hook.py the way a host does: a separate process fed JSON on stdin, knowing nothing of AIPM-MEMORY."""
    clean = {key: value for key, value in os.environ.items() if not key.startswith("AIPM_MEMORY_")}
    clean.update(env or {})
    started = time.monotonic()
    done = subprocess.run([sys.executable, str(script), *args], input=stdin, capture_output=True, env=clean, timeout=30)
    return done, time.monotonic() - started


class TempHome(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve() / "home"
        self.home.mkdir()
        self.work = Path(directory.name).resolve() / "work"
        self.work.mkdir()
        # Nothing here may read this machine's real settings or reach its real service.
        clean = patch.dict(os.environ)
        clean.start()
        self.addCleanup(clean.stop)
        for name in [name for name in os.environ if name.startswith("AIPM_MEMORY_")]:
            del os.environ[name]

    def serve(self, *args, **kwargs):
        server = Server(*args, **kwargs)
        self.addCleanup(server.close)
        return server


class LauncherReplaceTests(TempHome):
    def test_patiently_outlasts_two_refusals(self):
        with patch.object(launcher, "WINDOWS", True), patch.object(launcher.time, "sleep") as sleep:
            attempt = flaky(lambda: "moved")
            self.assertEqual(launcher.patiently(attempt), "moved")
            self.assertEqual(len(attempt.calls), 3)
            self.assertEqual(sleep.call_count, 2)

    def test_patiently_gives_up_at_once_when_the_outcome_is_settled(self):
        with patch.object(launcher, "WINDOWS", True), patch.object(launcher.time, "sleep"):
            attempt = flaky(lambda: "moved")
            with self.assertRaises(PermissionError):
                launcher.patiently(attempt, lambda: True)
            self.assertEqual(len(attempt.calls), 1)

    def test_first_install_succeeds_when_new_files_are_briefly_held(self):
        server = self.serve(release_files())
        rename, replace = flaky(os.rename), flaky(os.replace)
        with patch.object(launcher, "WINDOWS", True), patch.object(launcher.time, "sleep"), patch.object(
            launcher.os, "rename", rename
        ), patch.object(launcher.os, "replace", replace):
            script, hook_problem = launcher.select_release(server.origin, self.home)
            installed = launcher.install_launcher(self.home)
        self.assertGreaterEqual(len(rename.calls), 3)
        self.assertGreaterEqual(len(replace.calls), 3)
        self.assertEqual(script.read_bytes(), MEM_BYTES)
        self.assertIsNone(hook_problem)
        self.assertEqual((self.home / "hook.py").read_bytes(), SERVED_HOOK)
        self.assertEqual(installed.read_bytes(), (CLIENT / "launcher.py").read_bytes())


class LauncherHookTests(TempHome):
    def test_manifest_publishes_the_hook_hash_next_to_the_client(self):
        payload, manifest = releases.read_release()
        hook_bytes = (CLIENT / "hook.py").read_bytes()
        self.assertEqual(manifest["version"], mem.VERSION)
        self.assertEqual(manifest["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(manifest["path"], f"/client/releases/{manifest['sha256']}/mem.py")
        self.assertEqual(manifest["hook_sha256"], hashlib.sha256(hook_bytes).hexdigest())
        self.assertEqual(manifest["hook_size"], len(hook_bytes))
        self.assertLess(len(json.dumps(manifest)), 4096)

        # The launcher accepts exactly what releases.py publishes.
        server = self.serve(
            {
                "/client/manifest.json": json.dumps(manifest).encode(),
                manifest["path"]: payload,
                "/client/hook.py": releases.read_hook(),
            }
        )
        _, hook_problem = launcher.select_release(server.origin, self.home)
        self.assertIsNone(hook_problem)
        self.assertEqual((self.home / "hook.py").read_bytes(), hook_bytes)

    def test_hook_comes_only_from_the_server_and_follows_it(self):
        (self.home / "hook.py").write_bytes(b"LEFTOVER = True\n")
        server = self.serve(release_files())
        _, hook_problem = launcher.select_release(server.origin, self.home)
        self.assertIsNone(hook_problem)
        # Neither the file that was lying in <home> nor the hook.py beside launcher.py is kept.
        self.assertEqual((self.home / "hook.py").read_bytes(), SERVED_HOOK)

        newer = SERVED_HOOK + b"MARK = 2\n"
        server.files.update(release_files(newer))
        _, hook_problem = launcher.select_release(server.origin, self.home)
        self.assertIsNone(hook_problem)
        self.assertEqual((self.home / "hook.py").read_bytes(), newer)

    def test_hook_that_differs_from_the_manifest_is_refused(self):
        server = self.serve(release_files(SERVED_HOOK, served_hook=b"import os  # not what was promised\n"))
        script, hook_problem = launcher.select_release(server.origin, self.home)
        self.assertEqual(script.read_bytes(), MEM_BYTES)
        self.assertIn("differs", hook_problem)
        self.assertFalse((self.home / "hook.py").exists())

        # A verified hook that is already installed stays as it is.
        server.files.update(release_files())
        launcher.select_release(server.origin, self.home)
        server.files.update(release_files(SERVED_HOOK + b"MARK = 3\n", served_hook=b"tampered = 1\n"))
        _, hook_problem = launcher.select_release(server.origin, self.home)
        self.assertIn("differs", hook_problem)
        self.assertEqual((self.home / "hook.py").read_bytes(), SERVED_HOOK)

    def test_server_without_a_hook_installs_no_hook(self):
        server = self.serve(release_files(hook_bytes=None))
        _, hook_problem = launcher.select_release(server.origin, self.home)
        self.assertIn("does not publish", hook_problem)
        self.assertFalse((self.home / "hook.py").exists())

    def launch(self, origin, *argv):
        out, err = io.StringIO(), io.StringIO()
        env = {"AIPM_MEMORY_HOME": str(self.home), "AIPM_MEMORY_URL": origin}
        with patch.dict(os.environ, env), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = launcher.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def test_install_says_when_the_hook_is_missing_and_fails_only_if_it_was_asked_for(self):
        server = self.serve(release_files(hook_bytes=None))
        code, out, err = self.launch(server.origin, "install")
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), str(self.home / "launcher.py"))
        self.assertIn("hook.py was NOT installed", err)
        self.assertTrue((self.home / "launcher.py").is_file())

        code, _, err = self.launch(server.origin, "install", "--hook")
        self.assertEqual(code, 1)
        self.assertIn("hook.py was NOT installed", err)

        server.files.update(release_files())
        code, _, err = self.launch(server.origin, "install", "--hook")
        self.assertEqual(code, 0)
        self.assertIn("installed and verified", err)
        self.assertEqual((self.home / "hook.py").read_bytes(), SERVED_HOOK)

    def test_hook_config_needs_an_installed_hook(self):
        with self.assertRaises(ValueError):
            self.launch("https://memory.example.com", "hook-config")

    def test_hook_config_commands_carry_the_address_and_absolute_paths(self):
        (self.home / "hook.py").write_bytes(SERVED_HOOK)
        code, out, _ = self.launch("https://memory.example.com", "hook-config")
        self.assertEqual(code, 0)
        config = json.loads(out)["hooks"]
        self.assertEqual(sorted(config), ["PostToolUse", "PostToolUseFailure", "Stop"])
        for event, entries in config.items():
            words = shlex.split(entries[0]["hooks"][0]["command"])
            self.assertEqual(words[0], "python")
            self.assertEqual(Path(words[1]), self.home / "hook.py")
            self.assertTrue(Path(words[1]).is_absolute())
            self.assertNotIn("%", words[1])
            self.assertEqual(words[words.index("--url") + 1], "https://memory.example.com")
            self.assertEqual(Path(words[words.index("--home") + 1]), self.home)
            self.assertEqual(words[words.index("--event") + 1], event)
            self.assertEqual(words[words.index("--host") + 1], "claude-code")
            self.assertFalse(any("token" in word.lower() for word in words))

        _, out, _ = self.launch("https://memory.example.com", "hook-config", "--host", "codex")
        self.assertEqual(sorted(json.loads(out)["hooks"]), ["PostToolUse", "Stop"])

    def test_printed_hook_command_reaches_the_server_it_names(self):
        ingest = self.serve()
        (self.home / "hook.py").write_bytes((CLIENT / "hook.py").read_bytes())
        (self.home / "token").write_text("mem_test_token", encoding="utf-8")
        _, out, _ = self.launch(ingest.origin, "hook-config")
        words = shlex.split(json.loads(out)["hooks"]["PostToolUse"][0]["hooks"][0]["command"])
        # The host's environment knows nothing about AIPM-MEMORY: address and folder come from the command.
        self.assertEqual(Path(words[1]), self.home / "hook.py")
        done, _ = run_hook(words[2:], tool_payload(self.work), script=words[1])
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""))
        headers, body = ingest.received[0]
        self.assertEqual(headers["Authorization"], "Bearer mem_test_token")
        self.assertEqual(body["events"][0]["tool_name"], "Edit")
        self.assertEqual(spool_lines(self.home), [])


class HookBudgetTests(TempHome):
    def setUp(self):
        super().setUp()
        (self.home / "token").write_text("mem_test_token", encoding="utf-8")

    def args(self, origin):
        return ["--url", origin, "--home", str(self.home), "--host", "claude-code", "--event", "PostToolUse"]

    def test_sleeping_server_costs_at_most_the_budget_and_the_batch_is_spooled(self):
        server = self.serve(delay=20)
        started = time.monotonic()
        self.assertEqual(hook.main(self.args(server.origin), tool_payload(self.work)), 0)
        self.assertLess(time.monotonic() - started, hook.BUDGET + 0.3)
        spooled = spool_lines(self.home)
        self.assertEqual(len(spooled), 1)
        self.assertEqual(spooled[0]["events"][0]["tool_name"], "Edit")

        # The same from outside, as the host sees it: interpreter start-up included.
        done, elapsed = run_hook(self.args(server.origin), tool_payload(self.work))
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""))
        self.assertLess(elapsed, hook.BUDGET + 2.5)
        self.assertEqual(len(spool_lines(self.home)), 2)

    def test_slow_spool_is_not_drained_before_the_current_batch(self):
        old = write_spool(self.home, 150)
        server = self.serve(delay=20)
        started = time.monotonic()
        hook.main(self.args(server.origin), tool_payload(self.work))
        self.assertLess(time.monotonic() - started, hook.BUDGET + 0.3)
        # One attempt, for the current batch; nothing queued was lost.
        self.assertEqual([body["session_id"] for body in server.bodies()], ["sess-1"])
        self.assertEqual([batch["batch_id"] for batch in spool_lines(self.home)[:150]], old)
        self.assertEqual(len(spool_lines(self.home)), 151)

    def test_watchdog_spools_the_batch_when_a_send_never_returns(self):
        stuck = threading.Event()
        self.addCleanup(stuck.set)
        with patch.object(hook, "_post_batch", lambda *args, **kwargs: stuck.wait(30)):
            started = time.monotonic()
            self.assertEqual(hook.main(self.args("https://memory.example.com"), tool_payload(self.work)), 0)
            self.assertLess(time.monotonic() - started, hook.BUDGET + 0.3)
        self.assertEqual(len(spool_lines(self.home)), 1)

    def test_only_a_few_spooled_batches_are_resent_after_the_current_one(self):
        old = write_spool(self.home, 12)
        server = self.serve()
        hook.main(self.args(server.origin), tool_payload(self.work))
        sent = server.bodies()
        self.assertEqual(sent[0]["session_id"], "sess-1")
        self.assertEqual([body["batch_id"] for body in sent[1:]], old[: hook.DRAIN_BATCHES])
        self.assertEqual([batch["batch_id"] for batch in spool_lines(self.home)], old[hook.DRAIN_BATCHES :])
        self.assertEqual(list(self.home.glob("*.claim")), [])

    def test_exit_code_zero_and_silence_whatever_happens(self):
        good = tool_payload(self.work)
        down = "http://127.0.0.1:9"
        blocked = self.home / "not-a-folder"
        blocked.write_text("x", encoding="utf-8")
        safe = {"AIPM_MEMORY_HOME": str(self.home), "AIPM_MEMORY_URL": down}
        cases = {
            "bad json": (self.args(down), b"{not json", {}),
            "empty stdin": (self.args(down), b"", {}),
            "not an object": (self.args(down), b"[1, 2]", {}),
            "invalid bytes": (self.args(down), b"\xff\xfe\x00{", {}),
            "no token": (["--url", down, "--home", str(self.work)], good, {}),
            "server down": (self.args(down), good, {}),
            "broken arguments": (["--bogus", "--home", str(self.home), "--url"], good, safe),
            "help flag": (["-h"], good, safe),
            "address that is not allowed": (self.args("ftp://example.com/x y"), good, {}),
            "home is a file": (["--url", down, "--home", str(blocked)], good, {"AIPM_MEMORY_TOKEN": "mem_test_token"}),
            "non-ascii token": (self.args(down), good, {"AIPM_MEMORY_TOKEN": "令牌"}),
        }
        for name, (argv, stdin, env) in cases.items():
            with self.subTest(name):
                done, elapsed = run_hook(argv, stdin, env)
                self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""))
                self.assertLess(elapsed, hook.BUDGET + 2.5)

    def test_host_that_never_closes_stdin_does_not_hang_the_hook(self):
        started = time.monotonic()
        process = subprocess.Popen(
            [sys.executable, str(CLIENT / "hook.py"), *self.args("http://127.0.0.1:9")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            self.assertEqual(process.wait(15), 0)
            self.assertLess(time.monotonic() - started, hook.BUDGET + 2.5)
            self.assertEqual((process.stdout.read(), process.stderr.read()), (b"", b""))
        finally:
            process.kill()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()

    def test_exceptions_inside_the_hook_do_not_escape(self):
        with patch.object(hook, "normalize_hook_payload", side_effect=RuntimeError("boom")):
            self.assertEqual(hook.main(self.args("http://127.0.0.1:9"), tool_payload(self.work)), 0)


class HookAddressTests(TempHome):
    def setUp(self):
        super().setUp()
        (self.home / "token").write_text("mem_test_token", encoding="utf-8")

    def test_url_argument_wins_over_the_environment_default(self):
        server = self.serve()
        with patch.dict(os.environ, {"AIPM_MEMORY_URL": "http://127.0.0.1:9"}):
            hook.main(["--url", server.origin, "--home", str(self.home)], tool_payload(self.work))
        self.assertEqual(len(server.received), 1)
        self.assertEqual(spool_lines(self.home), [])

    def test_plain_http_to_another_machine_sends_nothing(self):
        for address in ("http://192.0.2.10:18766", "http://memory.example.com", "https://user@memory.example.com"):
            with self.subTest(address), patch.object(hook, "_post_batch") as post:
                self.assertEqual(hook.main(["--url", address, "--home", str(self.home)], tool_payload(self.work)), 0)
                post.assert_not_called()
                self.assertEqual(spool_lines(self.home), [])
        self.assertEqual(hook.trusted_origin("https://memory.example.com/"), "https://memory.example.com")
        self.assertEqual(hook.trusted_origin("http://localhost:18766"), "http://localhost:18766")

    def test_token_is_never_read_from_the_command_line(self):
        (self.home / "token").unlink()
        with patch.object(hook, "_post_batch") as post:
            hook.main(["--url", "https://memory.example.com", "--home", str(self.home), "--token", "mem_x"],
                      tool_payload(self.work))
            post.assert_not_called()
        token_file = self.work / "elsewhere-token"
        token_file.write_text("mem_from_file\n", encoding="utf-8")
        server = self.serve()
        with patch.dict(os.environ, {"AIPM_MEMORY_TOKEN_FILE": str(token_file)}):
            hook.main(["--url", server.origin, "--home", str(self.home)], tool_payload(self.work))
        self.assertEqual(server.received[0][0]["Authorization"], "Bearer mem_from_file")


class HookSpoolTests(TempHome):
    def test_batches_carry_an_id_and_events_a_utc_time(self):
        raw = json.loads(tool_payload(self.work, name="skills/demo/SKILL.md"))
        first = hook.normalize_hook_payload(raw, host="claude-code", event_name="PostToolUse")
        second = hook.normalize_hook_payload(raw, host="claude-code", event_name="PostToolUse")
        self.assertRegex(first["batch_id"], "^[0-9a-f]{32}$")
        self.assertNotEqual(first["batch_id"], second["batch_id"])
        self.assertEqual(len(first["events"]), 2)
        for event in first["events"]:
            self.assertRegex(event["ts"], TS_RE)
        # What the server already reads is still there, unchanged.
        self.assertEqual(
            sorted(first), ["auto_create", "batch_id", "events", "repo_name", "run_id", "session_id", "workflow_key"]
        )
        self.assertEqual(first["session_id"], "sess-1")
        self.assertEqual(first["repo_name"], "work")
        tool_event = first["events"][0]
        self.assertEqual(
            (tool_event["kind"], tool_event["tool_name"], tool_event["ok"]), ("tool_call", "Edit", True)
        )
        self.assertEqual(tool_event["data"]["files_changed"], ["skills/demo/SKILL.md"])
        stop = hook.normalize_hook_payload({"session_id": "s"}, host="codex", event_name="Stop")
        self.assertRegex(stop["events"][0]["ts"], TS_RE)

    def test_parallel_processes_append_without_losing_or_tearing_lines(self):
        script = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from client import hook\n"
            "for index in range(int(sys.argv[4])):\n"
            "    hook._append_spool(Path(sys.argv[2]), [{'batch_id': sys.argv[3] + '-' + str(index), 'pad': 'x' * 400}])\n"
        )
        workers, each = 6, 60
        running = [
            subprocess.Popen([sys.executable, "-c", script, str(ROOT), str(self.home), f"w{worker}", str(each)])
            for worker in range(workers)
        ]
        self.assertEqual([process.wait(60) for process in running], [0] * workers)
        raw = (self.home / "spool.jsonl").read_bytes().splitlines()
        self.assertEqual(len(raw), workers * each)
        ids = {json.loads(line)["batch_id"] for line in raw}
        self.assertEqual(ids, {f"w{worker}-{index}" for worker in range(workers) for index in range(each)})

    def test_appends_racing_a_drain_are_neither_lost_nor_taken_twice(self):
        script = (
            "import sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from pathlib import Path\n"
            "from client import hook\n"
            "for index in range(int(sys.argv[4])):\n"
            "    hook._append_spool(Path(sys.argv[2]), [{'batch_id': sys.argv[3] + '-' + str(index)}])\n"
        )
        workers, each = 4, 80
        running = [
            subprocess.Popen([sys.executable, "-c", script, str(ROOT), str(self.home), f"w{worker}", str(each)])
            for worker in range(workers)
        ]
        taken = []
        while any(process.poll() is None for process in running):
            for private, data in hook._claim_spool(self.home):
                taken.extend(batch["batch_id"] for batch in hook._parse_lines(data))
                late = private.read_bytes()[len(data) :]
                taken.extend(batch["batch_id"] for batch in hook._parse_lines(late))
                private.unlink()
            time.sleep(0.001)
        self.assertEqual([process.returncode for process in running], [0] * workers)
        taken.extend(batch["batch_id"] for batch in spool_lines(self.home))
        self.assertEqual(sorted(taken), sorted(f"w{worker}-{index}" for worker in range(workers) for index in range(each)))

    def test_two_hooks_never_resend_the_same_lines(self):
        old = write_spool(self.home, 8)
        server = self.serve()
        start = threading.Barrier(2)

        def drain():
            start.wait()
            hook._drain(server.origin, "mem_test_token", "claude-code", self.home, time.monotonic() + hook.BUDGET)

        threads = [threading.Thread(target=drain) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        sent = [body["batch_id"] for body in server.bodies()]
        kept = [batch["batch_id"] for batch in spool_lines(self.home)]
        self.assertEqual(len(sent), len(set(sent)))
        self.assertEqual(sorted(sent + kept), old)
        self.assertEqual(list(self.home.glob("*.claim")), [])

    def test_drain_keeps_only_the_newest_200_batches(self):
        old = write_spool(self.home, 250)
        server = self.serve(status=lambda nth: 200 if nth == 1 else 503)
        current = {"batch_id": "now", "events": [{"kind": "note"}]}
        self.assertTrue(hook.send_with_spool(server.origin, "mem_test_token", "codex", current, self.home))
        kept = [batch["batch_id"] for batch in spool_lines(self.home)]
        self.assertEqual(kept, old[-hook.MAX_SPOOL_LINES :])

    def test_unreachable_server_cannot_grow_the_spool_without_bound(self):
        old = write_spool(self.home, 250)
        current = {"batch_id": "now", "events": [{"kind": "note"}]}
        with patch.object(hook, "SPOOL_TRIM_BYTES", 1024):
            self.assertFalse(hook.send_with_spool("http://127.0.0.1:9", "mem_test_token", "codex", current, self.home))
        kept = [batch["batch_id"] for batch in spool_lines(self.home)]
        self.assertEqual(kept, old[-(hook.MAX_SPOOL_LINES - 1) :] + ["now"])

    def test_batch_the_server_refuses_for_good_is_dropped_not_requeued(self):
        write_spool(self.home, 2)
        server = self.serve(status=lambda nth: 422 if nth == 2 else 200)
        current = {"batch_id": "now", "events": [{"kind": "note"}]}
        hook.send_with_spool(server.origin, "mem_test_token", "codex", current, self.home)
        self.assertEqual([body["batch_id"] for body in server.bodies()], ["now", "old-000", "old-001"])
        self.assertEqual(spool_lines(self.home), [])

    def test_spool_claimed_by_a_killed_hook_is_picked_up_later(self):
        abandoned = self.home / f"spool-{int(time.time()) - 3600}-{'a' * 32}.claim"
        abandoned.write_text('{"batch_id":"orphan","events":[]}\n', encoding="utf-8")
        fresh = self.home / f"spool-{int(time.time())}-{'b' * 32}.claim"
        fresh.write_text('{"batch_id":"in-flight","events":[]}\n', encoding="utf-8")
        server = self.serve()
        current = {"batch_id": "now", "events": [{"kind": "note"}]}
        hook.send_with_spool(server.origin, "mem_test_token", "codex", current, self.home)
        self.assertEqual([body["batch_id"] for body in server.bodies()], ["now", "orphan"])
        self.assertFalse(abandoned.exists())
        self.assertTrue(fresh.exists())


class HookNonAsciiTests(TempHome):
    def setUp(self):
        super().setUp()
        (self.home / "token").write_text("mem_test_token", encoding="utf-8")

    def test_chinese_machine_name_and_paths_are_uploaded_intact(self):
        server = self.serve()
        folder = self.work / "梦境项目"
        folder.mkdir()
        with patch.object(hook.socket, "gethostname", return_value="研发-PC-01"):
            hook.main(["--url", server.origin, "--home", str(self.home)], tool_payload(folder, name="设计/玩法.md"))
        headers, body = server.received[0]
        self.assertEqual(headers["AIPM-Machine"], mem.header_name("研发-PC-01"))
        wrapped = headers["AIPM-Machine"]
        self.assertTrue(wrapped.startswith("=?base64?") and wrapped.endswith("?="))
        self.assertEqual(base64.b64decode(wrapped[len("=?base64?") : -2]).decode("utf-8"), "研发-PC-01")
        self.assertEqual(headers["AIPM-Agent"], "claude-code")
        self.assertEqual(body["repo_name"], "梦境项目")
        self.assertEqual(body["events"][0]["summary"], "调用 Edit：设计/玩法.md")
        self.assertEqual(body["events"][0]["data"]["files_changed"], ["设计/玩法.md"])
        self.assertEqual(spool_lines(self.home), [])

    def test_ascii_machine_name_is_sent_as_it_is(self):
        self.assertEqual(hook.header_name("DESKTOP-7Q2"), "DESKTOP-7Q2")
        for value in ("研发-PC-01", " padded ", "=?base64?x?=", "tab\there"):
            self.assertEqual(hook.header_name(value), mem.header_name(value))

    def test_stdin_is_utf8_with_the_machine_encoding_as_fallback(self):
        text = '{"cwd": "D:\\\\项目\\\\梦境"}'
        self.assertEqual(hook.decode_stdin(text.encode("utf-8")), text)
        self.assertEqual(hook.decode_stdin(b"\xef\xbb\xbf" + text.encode("utf-8")), text)
        with patch.object(hook.locale, "getencoding", return_value="gbk"):
            self.assertEqual(hook.decode_stdin(text.encode("gbk")), text)
        with patch.object(hook.locale, "getencoding", return_value="ascii"):
            self.assertIn("\ufffd", hook.decode_stdin(text.encode("gbk")))

    def test_hook_process_reads_utf8_stdin_whatever_the_console_encoding(self):
        server = self.serve()
        folder = self.work / "梦境项目"
        folder.mkdir()
        argv = ["--url", server.origin, "--home", str(self.home)]
        done, _ = run_hook(argv, tool_payload(folder, name="玩法.md"), {"PYTHONUTF8": "0", "PYTHONIOENCODING": "gbk"})
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"", b""))
        self.assertEqual(server.received[0][1]["events"][0]["summary"], "调用 Edit：玩法.md")


class HookAgainstAppTests(unittest.IsolatedAsyncioTestCase):
    async def test_app_accepts_a_hook_batch_with_batch_id_and_ts(self):
        from tests.support import serving_app, temporary_database  # needs PostgreSQL; skipped without it

        with temporary_database() as env:
            async with serving_app() as (_, http):
                raw = json.loads(tool_payload(ROOT, name="skills/demo/SKILL.md"))
                batch = hook.normalize_hook_payload(raw, host="claude-code", event_name="PostToolUse")
                reply = await http.post(
                    "/api/hooks/events",
                    json=batch,
                    headers={
                        "Authorization": f"Bearer {env['token']}",
                        "AIPM-Agent": "claude-code",
                        "AIPM-Machine": hook.header_name("研发-PC-01"),
                    },
                )
                self.assertEqual(reply.status_code, 200)
                self.assertEqual(reply.json()["accepted"], 2)


class ClientPortabilityTests(unittest.TestCase):
    def test_client_files_are_python_311_syntax_and_standard_library_only(self):
        for name in ("launcher.py", "mem.py", "hook.py"):
            with self.subTest(name):
                tree = ast.parse((CLIENT / name).read_bytes(), filename=name, feature_version=(3, 11))
                modules = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        modules.update(alias.name.split(".")[0] for alias in node.names)
                    elif isinstance(node, ast.ImportFrom):
                        modules.add((node.module or "").split(".")[0])
                self.assertLessEqual(modules, set(sys.stdlib_module_names))


if __name__ == "__main__":
    unittest.main()
