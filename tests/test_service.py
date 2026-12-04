import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from tests.support import serving_app, temporary_database


class ServiceAndMcpTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_readiness_web_and_client_downloads(self):
        with temporary_database():
            async with serving_app() as (_, http):
                self.assertEqual((await http.get("/health")).status_code, 200)
                ready = await http.get("/ready")
                self.assertEqual(ready.status_code, 200)
                self.assertEqual(ready.json()["database"], "ready")

                index = await http.get("/")
                self.assertEqual(index.status_code, 200)
                self.assertIn("AIPM-MEMORY", index.text)

                launcher = await http.get("/client/launcher.py")
                self.assertEqual(launcher.status_code, 200)
                self.assertEqual(launcher.headers["cache-control"], "no-store")
                source_launcher = Path(__file__).resolve().parents[1] / "client" / "launcher.py"
                self.assertEqual(launcher.content, source_launcher.read_bytes())

                hook = await http.get("/client/hook.py")
                self.assertEqual(hook.status_code, 200)
                source_hook = Path(__file__).resolve().parents[1] / "client" / "hook.py"
                self.assertEqual(hook.content, source_hook.read_bytes())

    async def test_manifest_content_addressed_immutability(self):
        with temporary_database():
            async with serving_app() as (_, http):
                with tempfile.TemporaryDirectory() as directory:
                    source = Path(directory, "mem.py")
                    payload = b'VERSION = "0.2.1"\n'
                    source.write_bytes(payload)
                    with patch.dict(os.environ, {"AIPM_MEMORY_CLIENT_FILE": str(source)}):
                        manifest = (await http.get("/client/manifest.json")).json()
                        self.assertEqual(manifest["version"], "0.2.1")
                        self.assertEqual(manifest["sha256"], hashlib.sha256(payload).hexdigest())
                        self.assertEqual((await http.get(manifest["path"])).content, payload)
                        source.write_bytes(b'VERSION = "0.2.2"\n')
                        self.assertEqual((await http.get(manifest["path"])).status_code, 404)

    async def test_mcp_auth_tool_discovery_and_status(self):
        with temporary_database() as env:
            async with serving_app() as (_, http):
                for headers in ({}, {"Authorization": "Bearer wrong-token"}):
                    resp = await http.post("/mcp", headers=headers)
                    self.assertEqual(resp.status_code, 401)
                    self.assertEqual(resp.headers["WWW-Authenticate"], "Bearer")

                http.headers["Authorization"] = f"Bearer {env['token']}"
                transport = streamable_http_client("http://127.0.0.1:18766/mcp", http_client=http)
                async with Client(transport) as session:
                    listing = await session.list_tools()
                    names = [tool.name for tool in listing.tools]
                    self.assertEqual(
                        names,
                        [
                            "memory_status",
                            "list_skills",
                            "start_run",
                            "log_event",
                            "finish_run",
                            "list_runs",
                            "get_run",
                            "skill_health",
                            "mine_workflow",
                            "propose_skill_change",
                            "manage_eval_cases",
                            "evaluate_proposal",
                        ],
                    )
                    self.assertIn("AIPM-MEMORY", session.instructions)
                    self.assertIn("不要直接改技能库里的文件", session.instructions)

                    res = await session.call_tool("memory_status", {})
                    self.assertFalse(res.is_error)
                    data = res.structured_content
                    self.assertEqual(data["service"], "aipm-memory")
                    self.assertEqual(data["user"], "tester")
                    self.assertEqual(data["database"], "ready")
                    self.assertFalse(data["recording_paused"])
