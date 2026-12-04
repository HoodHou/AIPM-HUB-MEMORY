import json
import unittest
from pathlib import Path

from mcp import Client
from mcp.server import MCPServer
from mcp.client.streamable_http import streamable_http_client

from memory import tools
from memory.skills_repo import version_of_text
from tests.support import serving_app, temporary_database

SKILL_V1 = """---
name: excel-export-check
description: 导出游戏配置表并执行前置个人服同步与静态校验时使用。
tags: config, export
---

# 导表与自检流程

1. 先同步个人服，避免校验读取到旧配置。
2. 执行导表命令，确认无报错退出。
3. 运行配置静态校验并保存通过日志。
"""

SKILL_V2 = """---
name: excel-export-check
description: 导出游戏配置表并执行前置个人服同步、冲突检查与静态校验时使用。
tags: config, export
---

# 导表与自检流程

1. 先同步个人服，避免校验读取到旧配置。
2. 检查目标表是否存在未合并冲突。
3. 执行导表命令，确认无报错退出。
4. 运行配置静态校验并保存通过日志。
"""


class SkillCultivationLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_agent_tool_registration_excludes_decisions(self):
        server = MCPServer("test")
        tools.register(server, lambda _: None)
        names = {tool.name for tool in await server.list_tools()}
        self.assertEqual(len(names), 12)
        self.assertTrue(names.isdisjoint({"apply_proposal", "rollback_skill", "promote_skill"}))

    async def test_daily_workflows_to_reusable_published_skill_and_rollback(self):
        with temporary_database() as env:
            skills_dir: Path = env["skills_dir"]
            publish_dir: Path = env["publish_dir"]

            async with serving_app() as (_, http):
                http.headers["Authorization"] = f"Bearer {env['token']}"
                transport = streamable_http_client("http://127.0.0.1:18766/mcp", http_client=http)
                async with Client(transport) as session:
                    # 1. Record 3 daily successful runs to cultivate a brand-new SKILL (0 -> 1).
                    run_ids = []
                    for idx in range(1, 4):
                        started = await session.call_tool(
                            "start_run",
                            {
                                "title": f"日常导表任务 #{idx}",
                                "workflow_key": "excel-export-check",
                                "goal": "安全导出并校验关卡表",
                            },
                        )
                        rid = started.structured_content["id"]
                        run_ids.append(rid)
                        await session.call_tool(
                            "log_event",
                            {"run_id": rid, "kind": "step", "phase": "sync_server", "summary": "同步个人服"},
                        )
                        if idx == 1:
                            await session.call_tool(
                                "log_event",
                                {
                                    "run_id": rid,
                                    "kind": "friction",
                                    "phase": "export",
                                    "summary": "第一次忘了同步个人服，校验失败重试",
                                },
                            )
                        await session.call_tool(
                            "log_event",
                            {"run_id": rid, "kind": "step", "phase": "export", "summary": "执行导表"},
                        )
                        await session.call_tool(
                            "log_event",
                            {"run_id": rid, "kind": "check_pass", "phase": "verify", "summary": "静态校验通过"},
                        )
                        await session.call_tool(
                            "finish_run",
                            {
                                "run_id": rid,
                                "outcome": "success",
                                "what_done": f"完成第 {idx} 次导表与静态校验",
                                "friction_and_fix": "先同步个人服避免旧表错误" if idx == 1 else "",
                                "reusable_steps": ["先同步个人服", "执行导表命令", "运行配置静态校验"],
                                "verification_evidence": "validate exit 0",
                            },
                        )
                        resp = await http.post(f"/api/runs/{rid}/verify", json={"verified": True, "note": "有效"})
                        self.assertEqual(resp.status_code, 200)

                    # 2. Mine the workflow -> verify recurring phases, reusable steps, and holdout split.
                    mined = (
                        await session.call_tool("mine_workflow", {"workflow_key": "excel-export-check"})
                    ).structured_content
                    self.assertEqual(mined["recommended_action"], "create_new_skill")
                    self.assertEqual(mined["counts"]["human_verified_golden"], 3)
                    self.assertEqual(
                        [p["phase"] for p in mined["recurring_phases"]],
                        ["sync_server", "export", "verify"],
                    )
                    self.assertEqual(len(mined["suggested_split"]["holdout_run_ids"]), 1)
                    self.assertEqual(len(mined["suggested_split"]["drafting_run_ids"]), 2)
                    drafting_ids = mined["suggested_split"]["drafting_run_ids"]
                    holdout_ids = mined["suggested_split"]["holdout_run_ids"]

                    # Secret-bearing proposals are refused before storage.
                    bad_prop = await session.call_tool(
                        "propose_skill_change",
                        {
                            "skill_name": "excel-export-check",
                            "kind": "create",
                            "title": "含密钥的错误提案",
                            "rationale": "测试守门",
                            "proposed_files": {
                                "SKILL.md": SKILL_V1 + "\nkey: sk-proj-1234567890abcdefghijklmnop\n"
                            },
                            "evidence_run_ids": drafting_ids,
                        },
                    )
                    self.assertTrue(bad_prop.is_error)
                    self.assertEqual((await http.get("/api/proposals")).json()["proposals"], [])

                    # 4. Submit clean creation proposal + add eval case + independent holdout evaluation.
                    prop1 = (
                        await session.call_tool(
                            "propose_skill_change",
                            {
                                "skill_name": "excel-export-check",
                                "kind": "create",
                                "title": "从三次成功导表沉淀初始 SKILL",
                                "rationale": "三次日常成功工作流步骤一致且覆盖了前置同步防坑",
                                "proposed_files": {"SKILL.md": SKILL_V1},
                                "evidence_run_ids": drafting_ids,
                                "change_items": [
                                    {
                                        "section": "导表与自检流程",
                                        "change_type": "add",
                                        "summary": "沉淀同步-导表-校验三步",
                                        "evidence_run_ids": drafting_ids,
                                    }
                                ],
                            },
                        )
                    ).structured_content
                    self.assertTrue(prop1["guardrail_report"]["passed"])

                    eval_case = (
                        await session.call_tool(
                            "manage_eval_cases",
                            {
                                "skill_name": "excel-export-check",
                                "action": "add",
                                "title": "标准关卡表导出校验",
                                "scenario_prompt": "需要修改关卡配置表并导出提交前自检",
                                "expected_checks": ["必须先同步个人服", "导表后必须运行静态校验"],
                                "anti_patterns": ["未同步个人服直接导表"],
                                "source_run_id": holdout_ids[0],
                            },
                        )
                    ).structured_content["case"]
                    self.assertEqual(eval_case["id"], "EC-1")

                    self.assertIsNone(eval_case["verified_by"])
                    verified = await http.post(f"/api/skills/excel-export-check/evals/{eval_case['id']}/verify")
                    self.assertEqual(verified.json()["case"]["verified_by"], env["actor"])

                    # Clean independent holdout evaluation.
                    clean_eval = (
                        await session.call_tool(
                            "evaluate_proposal",
                            {
                                "proposal_id": prop1["id"],
                                "mode": "holdout_review",
                                "verdict": "pass",
                                "summary": "留出案例覆盖全部检查项，无副作用",
                                "holdout_run_ids": holdout_ids,
                                "case_results": [{"case_id": eval_case["id"], "passed": True, "note": "全通过"}],
                            },
                        )
                    ).structured_content
                    self.assertFalse(clean_eval["evaluation"]["overlap_warning"])
                    self.assertEqual(clean_eval["proposal_status"], "evaluated")

                    preview = await http.get(f"/api/proposals/{prop1['id']}?sync_evals_file=true")
                    self.assertIn("evals/cases.json", preview.json()["proposed_files"])
                    response = await http.post(f"/api/proposals/{prop1['id']}/apply", json={
                        "decision_note": "核对差异和评估后采纳", "sync_evals_file": True,
                    })
                    response.raise_for_status()
                    applied1 = response.json()
                    self.assertIn("evals/cases.json", applied1["proposal"]["proposed_files"])
                    v1_digest = version_of_text(SKILL_V1)
                    self.assertEqual(applied1["current_digest"], v1_digest)
                    self.assertTrue((skills_dir / "excel-export-check" / "SKILL.md").is_file())
                    bundled_evals = json.loads(
                        (skills_dir / "excel-export-check" / "evals" / "cases.json").read_text(encoding="utf-8")
                    )
                    self.assertEqual(len(bundled_evals), 1)

                    # 6. Run 3 clean golden runs using v1, then optimize to v2, then record 3 degraded runs on v2.
                    v1_runs = []
                    for idx in range(3):
                        r = (
                            await session.call_tool(
                                "start_run",
                                {
                                    "title": f"使用 v1 执行 #{idx}",
                                    "workflow_key": "excel-export-check",
                                    "skills": ["excel-export-check"],
                                },
                            )
                        ).structured_content
                        v1_runs.append(r["id"])
                        await session.call_tool(
                            "finish_run",
                            {"run_id": r["id"], "outcome": "success", "what_done": "一次顺利通过"},
                        )
                        await http.post(f"/api/runs/{r['id']}/verify", json={"verified": True})

                    prop2 = (
                        await session.call_tool(
                            "propose_skill_change",
                            {
                                "skill_name": "excel-export-check",
                                "kind": "optimize",
                                "title": "补充冲突检查步骤",
                                "rationale": "预防多人改同一张配置表",
                                "proposed_files": {"SKILL.md": SKILL_V2},
                                "evidence_run_ids": [v1_runs[0]],
                            },
                        )
                    ).structured_content
                    self.assertIn("+2. 检查目标表是否存在未合并冲突。", prop2["diff_text"])
                    await session.call_tool("evaluate_proposal", {
                        "proposal_id": prop2["id"], "mode": "replay", "verdict": "warn", "summary": "建议试点",
                    })
                    response = await http.post(f"/api/proposals/{prop2['id']}/apply", json={"decision_note": "试点"})
                    response.raise_for_status()
                    applied2 = response.json()
                    v2_digest = version_of_text(SKILL_V2)
                    self.assertEqual(applied2["current_digest"], v2_digest)

                    # Simulate regression on v2 (3 runs with user corrections and failures).
                    for idx in range(3):
                        r = (
                            await session.call_tool(
                                "start_run",
                                {
                                    "title": f"使用 v2 出现退化 #{idx}",
                                    "workflow_key": "excel-export-check",
                                    "skills": ["excel-export-check"],
                                },
                            )
                        ).structured_content
                        await session.call_tool(
                            "log_event",
                            {
                                "run_id": r["id"],
                                "kind": "user_correction",
                                "phase": "conflict_check",
                                "summary": "步骤表述不清导致反复追问",
                            },
                        )
                        await session.call_tool(
                            "finish_run",
                            {"run_id": r["id"], "outcome": "failed" if idx < 2 else "success", "what_done": "执行不顺"},
                        )

                    health = (
                        await session.call_tool("skill_health", {"skill_name": "excel-export-check"})
                    ).structured_content
                    cmp = health["version_comparison"]
                    self.assertIsNotNone(cmp)
                    self.assertEqual(cmp["newer_digest"], v2_digest)
                    self.assertEqual(cmp["older_digest"], v1_digest)
                    self.assertTrue(cmp["regression_warning"])

                    # 7. One-click rollback back to v1 and verify files & digest match v1!
                    response = await http.post("/api/skills/excel-export-check/rollback", json={"reason": "退化告警"})
                    response.raise_for_status()
                    rb = response.json()
                    self.assertEqual(rb["current_digest"], v1_digest)
                    self.assertEqual(
                        (skills_dir / "excel-export-check" / "SKILL.md").read_text(encoding="utf-8"),
                        SKILL_V1,
                    )

                    # 8. Promote verified v1 to published -> syncs cleanly into AIPM_MEMORY_PUBLISH_DIR!
                    response = await http.post("/api/skills/excel-export-check/promote", json={"target_maturity": "published"})
                    response.raise_for_status()
                    promoted = response.json()
                    self.assertEqual(promoted["maturity"], "published")
                    self.assertTrue((publish_dir / "excel-export-check" / "SKILL.md").is_file())
                    self.assertTrue((publish_dir / "excel-export-check" / "evals" / "cases.json").is_file())

                    # 9. Portable vault export (memory:// tree).
                    exported = await http.get("/api/export")
                    self.assertEqual(exported.status_code, 200)
                    tree = exported.json()["tree"]
                    self.assertEqual(tree["memory://skills/"][0]["maturity"], "published")
