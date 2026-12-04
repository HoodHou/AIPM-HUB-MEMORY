import hashlib
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from client import hook, launcher


class ClientBridgeAndHookTests(unittest.TestCase):
    def test_hook_normalizes_detects_skill_digest_and_redacts_secrets(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            skill_file = Path(tmpdir) / "skills" / "demo-skill" / "SKILL.md"
            skill_file.parent.mkdir(parents=True)
            content = b"---\nname: demo-skill\ndescription: demo\n---\nbody\n"
            skill_file.write_bytes(content)
            expected_digest = hashlib.sha256(content).hexdigest()[:12]

            payload = {
                "session_id": "cc-sess-9",
                "cwd": tmpdir,
                "tool_name": "Read",
                "tool_input": {
                    "file_path": str(skill_file),
                    "note": "Authorization: Bearer super_secret_token_987654321",
                },
            }
            batch = hook.normalize_hook_payload(payload, host="claude-code", event_name="PostToolUse")
            self.assertEqual(batch["session_id"], "cc-sess-9")
            self.assertEqual(len(batch["events"]), 2)
            skill_ev = next(e for e in batch["events"] if e["kind"] == "skill_read")
            self.assertEqual(skill_ev["skill_name"], "demo-skill")
            self.assertEqual(skill_ev["skill_digest"], expected_digest)

            redacted = hook.redact_text("api_key=abcdef1234567890 and ghp_1234567890abcdefghijklmnop")
            self.assertNotIn("abcdef1234567890", redacted)
            self.assertNotIn("ghp_1234567890", redacted)
            self.assertIn("[REDACTED]", redacted)

    def test_hook_spools_when_offline_and_drains_when_online(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append(body)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"accepted":1}')

            def log_message(self, *_args):
                pass

        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            batch1 = {"session_id": "s1", "events": [{"kind": "tool_call", "summary": "offline event"}]}
            # 1. Offline send spools locally.
            sent = hook.send_with_spool("http://127.0.0.1:1", "tok", "codex", batch1, home)
            self.assertFalse(sent)
            self.assertTrue((home / "spool.jsonl").is_file())
            # The hook leaves the server alone for OFFLINE_PAUSE seconds after a failure; let that time pass.
            past = time.time() - hook.OFFLINE_PAUSE - 1
            os.utime(home / "offline", (past, past))

            # 2. Bring up local server -> next send delivers batch2 first, then drains batch1 and empties the spool.
            server = HTTPServer(("127.0.0.1", 0), Handler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                batch2 = {"session_id": "s1", "events": [{"kind": "tool_call", "summary": "online event"}]}
                sent2 = hook.send_with_spool(f"http://127.0.0.1:{port}", "tok", "codex", batch2, home)
                self.assertTrue(sent2)
                self.assertFalse((home / "spool.jsonl").exists())
                self.assertEqual(len(received), 2)
                self.assertEqual(received[0]["events"][0]["summary"], "online event")
                self.assertEqual(received[1]["events"][0]["summary"], "offline event")
            finally:
                server.shutdown()
                server.server_close()

    def test_launcher_select_release_and_install(self):
        client_bytes = (Path(__file__).resolve().parents[1] / "client" / "mem.py").read_bytes()
        hook_bytes = (Path(__file__).resolve().parents[1] / "client" / "hook.py").read_bytes()
        digest = hashlib.sha256(client_bytes).hexdigest()
        manifest = {
            "version": "0.1.0",
            "path": f"/client/releases/{digest}/mem.py",
            "sha256": digest,
            "size": len(client_bytes),
            "hook_sha256": hashlib.sha256(hook_bytes).hexdigest(),
            "hook_size": len(hook_bytes),
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/client/manifest.json":
                    data = json.dumps(manifest).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(data)
                elif self.path == manifest["path"]:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.end_headers()
                    self.wfile.write(client_bytes)
                elif self.path == "/client/hook.py":
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.end_headers()
                    self.wfile.write(hook_bytes)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *_args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        origin = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                home = Path(tmpdir)
                selected, hook_problem = launcher.select_release(origin, home)
                self.assertEqual(selected.parent.name, "0.1.0")
                self.assertEqual(selected.stem, digest)
                self.assertIsNone(hook_problem)
                self.assertEqual((home / "hook.py").read_bytes(), hook_bytes)

                installed = launcher.install_launcher(home)
                self.assertTrue(installed.is_file())

                # Shutdown server -> offline fallback still loads verified cached release.
                server.shutdown()
                fallback, hook_problem = launcher.select_release(origin, home)
                self.assertEqual(fallback, selected)
                self.assertIn("manifest unavailable", hook_problem)
        finally:
            server.server_close()
