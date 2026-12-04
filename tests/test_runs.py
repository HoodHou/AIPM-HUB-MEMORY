import unittest

from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from tests.support import serving_app, temporary_database


class TelemetryRunsTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_and_hook_dual_channel_telemetry_and_privacy(self):
        with temporary_database() as env:
            async with serving_app() as (_, http):
                http.headers["Authorization"] = f"Bearer {env['token']}"
                transport = streamable_http_client("http://127.0.0.1:18766/mcp", http_client=http)
                async with Client(transport) as session:
                    # 1. Start a workflow run with optional AIPM-HUB linkage & session_id.
                    started = await session.call_tool(
                        "start_run",
                        {
                            "title": "导出关卡配置并自检",
                            "workflow_key": "excel-export-check",
                            "goal": "导出配置表且通过全部静态检查",
                            "session_id": "sess-alpha-01",
                            "hub_task_id": "DG-88",
                            "hub_pipeline_id": "pipe-level",
                            "hub_pipeline_step": "数值配置",
                            "tags": ["config", "pilot"],
                        },
                    )
                    self.assertFalse(started.is_error)
                    run_id = started.structured_content["id"]
                    self.assertEqual(run_id, "MR-1")
                    self.assertEqual(started.structured_content["hub"]["task_id"], "DG-88")

                    # 2. Explicit MCP events: step, friction, check_pass.
                    ev1 = await session.call_tool(
                        "log_event",
                        {
                            "run_id": run_id,
                            "kind": "friction",
                            "phase": "export",
                            "summary": "未先同步个人服导致校验读到旧数据",
                        },
                    )
                    self.assertFalse(ev1.is_error)
                    self.assertEqual(ev1.structured_content["metrics"]["friction_count"], 1)

                    # 3. Secret rejection guardrail on MCP log_event (R7).
                    secret_ev = await session.call_tool(
                        "log_event",
                        {
                            "run_id": run_id,
                            "kind": "note",
                            "summary": "用到了 sk-proj-abcdefghijklmnopqrstuvwxyz123456 测试",
                        },
                    )
                    self.assertTrue(secret_ev.is_error)

                    # 4. Dual-channel Hook ingestion correlated by session_id + auto-redaction.
                    hook_resp = await http.post(
                        "/api/hooks/events",
                        json={
                            "session_id": "sess-alpha-01",
                            "repo_name": "game-client",
                            "events": [
                                {
                                    "kind": "tool_call",
                                    "tool_name": "Edit",
                                    "ok": True,
                                    "summary": "更新配置脚本，顺带清理了 token=secret_value_1234567890",
                                    "data": {"files_changed": ["tools/export.py"]},
                                },
                                {
                                    "kind": "skill_read",
                                    "skill_name": "excel-export-check",
                                    "skill_file": "SKILL.md",
                                    "skill_digest": "abc123def456",
                                    "summary": "读取技能",
                                },
                            ],
                        },
                    )
                    self.assertEqual(hook_resp.status_code, 200)
                    hook_data = hook_resp.json()
                    self.assertEqual(hook_data["run_id"], run_id)
                    self.assertEqual(hook_data["accepted"], 2)
                    self.assertGreaterEqual(hook_data["redacted"], 1)

                    # 5. Finish run & verify L0 / L1 / L2 progressive retrieval.
                    finished = await session.call_tool(
                        "finish_run",
                        {
                            "run_id": run_id,
                            "outcome": "success",
                            "what_done": "同步个人服后重新导表，全部校验通过",
                            "friction_and_fix": "先执行 sync-server 再导表即可避免旧数据报错",
                            "skill_feedback": "缺少导表前同步个人服的前置步骤",
                            "reusable_steps": ["先同步个人服", "执行导表脚本", "运行配置校验"],
                            "verification_evidence": "check_config.py exit 0 (0 errors)",
                        },
                    )
                    self.assertFalse(finished.is_error)
                    self.assertEqual(finished.structured_content["outcome"], "success")
                    self.assertFalse(finished.structured_content["verified"])

                    l0 = (await session.call_tool("get_run", {"run_id": run_id, "layer": "L0"})).structured_content
                    self.assertNotIn("events", l0)
                    self.assertNotIn("summary", l0)
                    l1 = (await session.call_tool("get_run", {"run_id": run_id, "layer": "L1"})).structured_content
                    self.assertIn("summary", l1)
                    self.assertNotIn("events", l1)
                    self.assertIn("tools/export.py", l1["files_changed"])
                    l2 = (await session.call_tool("get_run", {"run_id": run_id, "layer": "L2"})).structured_content
                    self.assertEqual(len(l2["events"]), 5)
                    hook_event = next(e for e in l2["events"] if e["source"] == "hook" and e["kind"] == "tool_call")
                    self.assertIn("[REDACTED]", hook_event["summary"])
                    self.assertNotIn("secret_value_1234567890", hook_event["summary"])

                    # 6. Human verifies as Golden Run via REST API.
                    ver = await http.post(
                        f"/api/runs/{run_id}/verify",
                        json={"verified": True, "note": "人工验收导出结果无误"},
                    )
                    self.assertEqual(ver.status_code, 200)
                    self.assertTrue(ver.json()["verified"])

                    # 7. Privacy pause toggle blocks new MCP runs and silently skips hook uploads (R8).
                    pause = await http.post("/api/me/recording", json={"paused": True})
                    self.assertEqual(pause.status_code, 200)
                    self.assertTrue(pause.json()["recording_paused"])

                    blocked = await session.call_tool("start_run", {"title": "暂停期间不应记录"})
                    self.assertTrue(blocked.is_error)

                    skipped_hook = await http.post(
                        "/api/hooks/events",
                        json={"session_id": "sess-paused", "events": [{"kind": "tool_call", "summary": "ignored"}]},
                    )
                    self.assertEqual(skipped_hook.status_code, 200)
                    self.assertTrue(skipped_hook.json()["paused"])
                    self.assertEqual(skipped_hook.json()["accepted"], 0)

                    # Resume & delete run check (R8).
                    await http.post("/api/me/recording", json={"paused": False})
                    deleted = await http.delete(f"/api/runs/{run_id}?reason=测试删除")
                    self.assertEqual(deleted.status_code, 200)
                    missing = await session.call_tool("get_run", {"run_id": run_id, "layer": "L0"})
                    self.assertTrue(missing.is_error)
