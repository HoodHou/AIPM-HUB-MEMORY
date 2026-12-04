"""MCP tools for AIPM-MEMORY: telemetry runs, workflow mining, and evidence-bound skill cultivation."""

import base64
import binascii
from collections.abc import Callable
from dataclasses import replace
from typing import Annotated, Any, Literal

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from memory import VERSION, analytics, cultivation, runs, skills_repo
from memory.auth import Actor, Identify, Refused, acting
from memory.db import database_ready
from memory.models import SkillProposal, WorkflowRun

READ = ToolAnnotations(read_only_hint=True, open_world_hint=False)
STEP = ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=False)
DISK = ToolAnnotations(read_only_hint=False, destructive_hint=True, open_world_hint=False)
HEADER_LIMIT = 200
_BASE64_PREFIX = "=?base64?"
_BASE64_SUFFIX = "?="

INSTRUCTIONS = """\
AIPM-MEMORY（按需安装的独立技能培养 MCP）。你以令牌所属成员的身份工作，核心目标是通过日常真实工作流的打点与复盘，持续把成功工作流沉淀并优化成可复用的 SKILL。

日常打点顺序：
用户暂停记录时跳过打点。其余每项用户交办的工作都遵循以下顺序。
1. 开始时调用 start_run，填写 workflow_key、title 和 skills。来自 AIPM-HUB 时传入对应的工作项、管线、步骤和版本。
2. 用 log_event 记录关键步骤、卡点、纠正和验证结果。Hook 自动补充工具调用和技能指纹。
3. 结束时调用 finish_run，提交真实结果、验证证据、可复用步骤和技能反馈，并执行返回的 next。请先脱敏。

提炼与优化 SKILL 顺序：
1. 用 list_runs / get_run(layer="L0"/"L1"/"L2") 渐进查阅轨迹；用 skill_health 看各版本通过率、用户纠正次数和摩擦热点；用 mine_workflow 对齐多次成功黄金样本与摩擦样本，并优先按 suggested_split 留出部分案例做独立评估。
2. 基于证据调用 propose_skill_change 提交新建（create）、小步优化（optimize）或精简（prune）提案。每处改动必须绑定真实 evidence_run_ids，严禁整篇重写或把个人路径/单次任务号写死在技能里。
3. 为目标技能用 manage_eval_cases 沉淀 3~10 条脱敏回归考题，再用 evaluate_proposal 以独立评审视角记录留出案例回看或考题回归结论。
4. 不要直接改技能库里的文件。完成提案和评估后，向用户报告提案编号、Diff、证据和评估结论，由管理者在网页「优化提案」采纳或驳回。提案被采纳之前不得说已经生效。
5. 新版上线后继续记录；退回旧版和改成熟度由管理者在网页上做。
"""

EventKind = Literal[
    "step",
    "tool_call",
    "tool_error",
    "skill_read",
    "friction",
    "user_correction",
    "workaround",
    "skill_gap",
    "decision",
    "check_pass",
    "check_fail",
    "note",
]
RunOutcome = Literal["success", "partial", "failed", "abandoned"]
Layer = Literal["L0", "L1", "L2"]
ProposalKind = Literal["create", "optimize", "prune"]
EvalMode = Literal["holdout_review", "replay", "ab_compare"]
EvalVerdict = Literal["pass", "warn", "fail"]
Maturity = Literal["draft", "incubating", "reusable", "published", "archived"]


def _header(ctx: Context, name: str) -> str:
    raw = (ctx.headers or {}).get(name)
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if value.startswith(_BASE64_PREFIX):
        if len(value) < len(_BASE64_PREFIX) + len(_BASE64_SUFFIX) or not value.endswith(_BASE64_SUFFIX):
            return ""
        payload = value[len(_BASE64_PREFIX) : -len(_BASE64_SUFFIX)]
        try:
            decoded = base64.b64decode(payload, validate=True)
            if base64.b64encode(decoded).decode("ascii") != payload:
                return ""
            value = decoded.decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return ""
    if "\x00" in value:
        return ""
    return " ".join(value.split())[:HEADER_LIMIT]


def _host(ctx: Context) -> str:
    client = getattr(ctx.session, "client_params", None)
    info = client.client_info if client else None
    if info is not None and info.name:
        return "/".join(part for part in (info.name, info.version) if part)[:HEADER_LIMIT]
    return _header(ctx, "aipm-agent")


def caller(identify: Identify, ctx: Context) -> Actor:
    who = identify((ctx.headers or {}).get("authorization"))
    if who is None:
        raise ToolError("需要有效的个人令牌")
    return replace(who, via="mcp", agent=_host(ctx), machine=_header(ctx, "aipm-machine"))


def register(server: MCPServer, identify: Identify) -> None:
    def run_tx(ctx: Context, action: Callable[[Session, Actor], dict[str, Any]]) -> dict[str, Any]:
        who = caller(identify, ctx)
        try:
            with acting(who) as db:
                return action(db, who)
        except Refused as refusal:
            raise ToolError(str(refusal)) from None

    @server.tool(annotations=READ)
    def memory_status(ctx: Context) -> dict[str, Any]:
        """查看当前连接身份、数据库就绪状态、记录开关状态、主技能库/发布目录与基本统计。"""
        who = caller(identify, ctx)
        ready = database_ready()
        counts = {"runs": 0, "open_proposals": 0}
        if ready:
            with acting(who) as db:
                visible = select(func.count(WorkflowRun.id)).where(WorkflowRun.status != "deleted")
                if not who.manages:
                    visible = visible.where((WorkflowRun.actor_id == who.id) | WorkflowRun.verified)
                counts["runs"] = db.scalar(visible) or 0
                counts["open_proposals"] = int(
                    db.scalar(
                        select(func.count(SkillProposal.id)).where(
                            SkillProposal.status.in_(("draft", "evaluated", "approved"))
                        )
                    )
                    or 0
                )
        return {
            "service": "aipm-memory",
            "version": VERSION,
            "user": who.id,
            "name": who.name,
            "role": who.role,
            "recording_paused": who.recording_paused,
            "database": "ready" if ready else "unavailable",
            **({
                "skills_dir": str(skills_repo.library_dir()),
                "publish_dir": str(skills_repo.publish_dir()) if skills_repo.publish_dir() else None,
            } if who.admin else {}),
            "counts": counts,
        }

    @server.tool(annotations=READ)
    def list_skills(ctx: Context) -> dict[str, Any]:
        """列出所有磁盘技能库与培养台账中的技能，含当前内容指纹、行数、成熟度、运行数、黄金样本数和待处理提案数。"""
        return run_tx(ctx, lambda db, _who: {"skills": cultivation.list_skills(db)})

    @server.tool(annotations=STEP)
    def start_run(
        ctx: Context,
        title: Annotated[str, Field(description="本次日常工作流的简短标题，如“拆解新赛季关卡难度调整”")],
        workflow_key: Annotated[
            str, Field(description="同类工作流的归类标识，用于后续多样本聚合，如 break-down-gameplay 或 excel-export-check")
        ] = "daily-workflow",
        goal: Annotated[str, Field(description="本次工作的预期目标或成功标准")] = "",
        skills: Annotated[
            list[str] | None, Field(description="本次预计使用的技能名列表（服务端会自动补全磁盘技能的当前版本指纹）")
        ] = None,
        session_id: Annotated[str, Field(description="会话标识；与本地 Hook 保持一致时可自动归并同一会话的底层打点")] = "",
        hub_task_id: Annotated[str | None, Field(description="可选：关联的 AIPM-HUB 工作项编号，如 DG-42")] = None,
        hub_pipeline_id: Annotated[str | None, Field(description="可选：关联的 AIPM-HUB 管线编号")] = None,
        hub_pipeline_step: Annotated[str | None, Field(description="可选：关联的管线步骤名称")] = None,
        hub_pipeline_revision: Annotated[int | None, Field(description="可选：关联的管线版本号")] = None,
        model: Annotated[str, Field(description="可选：当前执行使用的模型名称")] = "",
        repo_name: Annotated[str, Field(description="可选：当前项目或仓库名")] = "",
        tags: Annotated[list[str] | None, Field(description="可选：便于检索的标签")] = None,
    ) -> dict[str, Any]:
        """开启一次工作流打点，返回 run_id（如 MR-1）。支持日常任意工作流，也可按需关联 AIPM-HUB 工作项。"""
        sid = session_id.strip()
        return run_tx(
            ctx,
            lambda db, who: runs.start_run(
                db,
                who,
                title=title,
                workflow_key=workflow_key,
                goal=goal,
                skills=skills,
                session_id=sid,
                hub_task_id=hub_task_id,
                hub_pipeline_id=hub_pipeline_id,
                hub_pipeline_step=hub_pipeline_step,
                hub_pipeline_revision=hub_pipeline_revision,
                model=model,
                repo_name=repo_name,
                tags=tags,
                skill_digest_resolver=skills_repo.resolve_digest,
            ),
        )

    @server.tool(annotations=STEP)
    def log_event(
        ctx: Context,
        run_id: Annotated[str, Field(description="工作流记录编号，如 MR-1")],
        kind: Annotated[
            EventKind,
            Field(
                description="事件类型：step(步骤)、skill_read(读技能)、friction(卡点)、user_correction(用户纠正)、"
                "workaround(绕路解法)、skill_gap(技能缺漏)、check_pass/check_fail(检查结果)、tool_call/tool_error、decision、note"
            ),
        ],
        summary: Annotated[str, Field(description="简短清晰的脱敏说明，勿含密钥或令牌")],
        phase: Annotated[str, Field(description="当前所处工作流阶段名，便于跨运行对齐步骤主干")] = "",
        skill_name: Annotated[str | None, Field(description="涉及的技能名（如有）")] = None,
        skill_file: Annotated[str | None, Field(description="涉及的技能文件，默认 SKILL.md")] = None,
        skill_digest: Annotated[str | None, Field(description="技能文件版本指纹，省略时自动从本地技能库解析")] = None,
        tool_name: Annotated[str | None, Field(description="涉及的工具或命令类别名")] = None,
        ok: Annotated[bool | None, Field(description="该事件是否成功")] = None,
        duration_ms: Annotated[int | None, Field(ge=0, description="可选耗时（毫秒）")] = None,
        data: Annotated[dict[str, Any] | None, Field(description="可选结构化扩展字段（如 files_changed、is_retry）")] = None,
    ) -> dict[str, Any]:
        """向进行中的工作流追加一条关键打点事件，并实时更新该运行的计数指标。"""
        return run_tx(
            ctx,
            lambda db, who: runs.log_event(
                db,
                who,
                run_id=run_id,
                kind=kind,
                summary=summary,
                phase=phase,
                skill_name=skill_name,
                skill_file=skill_file,
                skill_digest=skill_digest,
                tool_name=tool_name,
                ok=ok,
                duration_ms=duration_ms,
                data=data,
                skill_digest_resolver=skills_repo.resolve_digest,
            ),
        )

    @server.tool(annotations=STEP)
    def finish_run(
        ctx: Context,
        run_id: Annotated[str, Field(description="工作流记录编号，如 MR-1")],
        outcome: Annotated[RunOutcome, Field(description="最终结果：success / partial / failed / abandoned")],
        what_done: Annotated[str, Field(description="本次实际完成了什么产出")],
        friction_and_fix: Annotated[str, Field(description="过程中卡在哪、绕了什么弯、怎么解决的")] = "",
        skill_feedback: Annotated[str, Field(description="所用 SKILL 哪里有用、哪里缺失/模糊/多余")] = "",
        reusable_steps: Annotated[
            list[str] | None, Field(description="本次验证有效、值得沉淀进 SKILL 的可复用步骤列表")
        ] = None,
        open_issues: Annotated[str, Field(description="尚未解决或待后续跟进的问题")] = "",
        verification_evidence: Annotated[str, Field(description="客观验证依据，如跑过的测试、检查命令结果或人验收结论")] = "",
        l0_one_liner: Annotated[str, Field(description="可选的一句话 L0 摘要；不填时自动生成")] = "",
        files_changed: Annotated[list[str] | None, Field(description="可选：本次改动的文件相对路径列表")] = None,
        skills_used: Annotated[list[str] | None, Field(description="可选：补充本次实际读过的技能名列表")] = None,
        tags: Annotated[list[str] | None, Field(description="可选：补充标签")] = None,
        duration_sec: Annotated[int | None, Field(ge=0, description="可选：显式耗时（秒），不填按起止时间计算")] = None,
    ) -> dict[str, Any]:
        """结束一次工作流打点，写入结构化五栏小结和 L0 摘要。后续可由人在网页端确认标为黄金样本。"""
        return run_tx(
            ctx,
            lambda db, who: runs.finish_run(
                db,
                who,
                run_id=run_id,
                outcome=outcome,
                what_done=what_done,
                friction_and_fix=friction_and_fix,
                skill_feedback=skill_feedback,
                reusable_steps=reusable_steps,
                open_issues=open_issues,
                verification_evidence=verification_evidence,
                l0_one_liner=l0_one_liner,
                files_changed=files_changed,
                skills_used=skills_used,
                tags=tags,
                duration_sec=duration_sec,
                skill_digest_resolver=skills_repo.resolve_digest,
            ),
        )

    @server.tool(annotations=READ)
    def list_runs(
        ctx: Context,
        workflow_key: Annotated[str | None, Field(description="按工作流归类标识筛选")] = None,
        skill_name: Annotated[str | None, Field(description="按使用的技能名筛选")] = None,
        skill_digest: Annotated[str | None, Field(description="配合 skill_name 按特定版本指纹筛选")] = None,
        outcome: Annotated[str | None, Field(description="按结果筛选：in_progress / success / partial / failed / abandoned")] = None,
        verified_only: Annotated[bool, Field(description="true 时只看人工确认过的黄金样本")] = False,
        hub_task_id: Annotated[str | None, Field(description="按关联的 AIPM-HUB 工作项编号筛选")] = None,
        mine: Annotated[bool, Field(description="true 时只看自己的记录")] = False,
        limit: Annotated[int, Field(ge=1, le=100, description="返回上限，默认 20")] = 20,
    ) -> dict[str, Any]:
        """按条件列出历史工作流打点记录（L0 精简摘要层，节省上下文）。"""
        return run_tx(
            ctx,
            lambda db, who: {
                "runs": runs.list_runs(
                    db,
                    who,
                    workflow_key=workflow_key,
                    skill_name=skill_name,
                    skill_digest=skill_digest,
                    outcome=outcome,
                    verified_only=verified_only,
                    hub_task_id=hub_task_id,
                    mine=mine,
                    limit=limit,
                )
            },
        )

    @server.tool(annotations=READ)
    def get_run(
        ctx: Context,
        run_id: Annotated[str, Field(description="工作流记录编号，如 MR-1")],
        layer: Annotated[Layer, Field(description="读取层级：L0(一句话与指标)、L1(步骤轨迹+卡点+五栏小结)、L2(含完整事件流)")] = "L1",
    ) -> dict[str, Any]:
        """按三层渐进摘要读取单条工作流打点详情。优先读 L0/L1，需要追查具体步骤再读 L2。"""
        return run_tx(ctx, lambda db, who: runs.get_run(db, who, run_id, layer=layer))

    @server.tool(annotations=READ)
    def skill_health(
        ctx: Context,
        skill_name: Annotated[str, Field(description="技能名称（目录名），如 break-down-gameplay")],
        days: Annotated[int, Field(ge=1, le=365, description="统计最近多少天，默认 90")] = 90,
    ) -> dict[str, Any]:
        """查看指定技能的体检数据：总指标、按版本指纹拆分对比、新旧版本自动 A/B 退化预警、高频摩擦热点和技能反馈。"""
        return run_tx(ctx, lambda db, _who: analytics.skill_health(db, skill_name, days=days))

    @server.tool(annotations=READ)
    def mine_workflow(
        ctx: Context,
        workflow_key: Annotated[str | None, Field(description="要挖掘的工作流标识，如 break-down-gameplay")] = None,
        skill_name: Annotated[str | None, Field(description="要挖掘的技能名，可与 workflow_key 二选一或组合")] = None,
        limit: Annotated[int, Field(ge=1, le=100, description="最多聚合多少条已结束运行，默认 30")] = 30,
    ) -> dict[str, Any]:
        """聚合同一工作流或技能的成功黄金样本与摩擦/失败对照样本，抽取稳定阶段主干、高频可复用步骤、摩擦热点，并给出起草/留出评估的样本切分建议。"""
        return run_tx(
            ctx,
            lambda db, _who: analytics.mine_workflow(db, workflow_key=workflow_key, skill_name=skill_name, limit=limit),
        )

    @server.tool(annotations=STEP)
    def propose_skill_change(
        ctx: Context,
        skill_name: Annotated[str, Field(description="技能目录名（小写字母、数字、连字符/下划线）")],
        kind: Annotated[ProposalKind, Field(description="create(从成功工作流沉淀新技能) / optimize(小步优化) / prune(精简去冗余)")],
        title: Annotated[str, Field(description="本次修改提案的一句话标题")],
        rationale: Annotated[str, Field(description="归因与修改依据：为什么确认是技能问题而非外部环境问题")],
        proposed_files: Annotated[
            dict[str, str],
            Field(description="拟新增或修改的文件内容映射，键为技能目录内相对路径，如 {'SKILL.md': '...', 'references/checklist.md': '...'}"),
        ],
        evidence_run_ids: Annotated[list[str], Field(description="支撑本次提案的真实运行号列表，如 ['MR-1', 'MR-2']，不能为空")],
        change_items: Annotated[
            list[dict[str, Any]] | None,
            Field(description="逐处改动清单，每项建议含 section / change_type / summary / evidence_run_ids / attribution"),
        ] = None,
        deleted_files: Annotated[list[str] | None, Field(description="可选：拟删除的旧附件相对路径列表")] = None,
    ) -> dict[str, Any]:
        """提交技能新建/小步优化/精简提案。服务端自动生成 unified diff 并运行静态守门（frontmatter、行数上限、密钥拦截、去特化提醒）。不会直接改写磁盘文件。"""
        return run_tx(
            ctx,
            lambda db, who: cultivation.propose_skill_change(
                db,
                who,
                skill_name=skill_name,
                kind=kind,
                title=title,
                rationale=rationale,
                proposed_files=proposed_files,
                evidence_run_ids=evidence_run_ids,
                change_items=change_items,
                deleted_files=deleted_files,
            ),
        )

    @server.tool(annotations=STEP)
    def manage_eval_cases(
        ctx: Context,
        skill_name: Annotated[str, Field(description="技能目录名")],
        action: Annotated[Literal["list", "add", "deactivate"], Field(description="操作类型：list / add / deactivate")] = "list",
        title: Annotated[str, Field(description="add 时必填：考题名称")] = "",
        scenario_prompt: Annotated[str, Field(description="add 时必填：脱敏后的真实任务场景输入")] = "",
        expected_checks: Annotated[list[str] | None, Field(description="add 时必填：通过该考题必须满足的验收检查项列表")] = None,
        anti_patterns: Annotated[list[str] | None, Field(description="可选：要防止复发的历史反模式或常见坑")] = None,
        source_run_id: Annotated[str | None, Field(description="可选：该考题脱敏自哪条历史运行（如 MR-3）")] = None,
        case_id: Annotated[str | None, Field(description="deactivate 时必填：考题编号（如 EC-1）")] = None,
        include_inactive: Annotated[bool, Field(description="list 时是否包含已停用考题")] = False,
    ) -> dict[str, Any]:
        """管理技能配套的脱敏回归考题库（evals），让技能优化有客观可复用的回归基线。"""
        return run_tx(
            ctx,
            lambda db, who: cultivation.manage_eval_cases(
                db,
                who,
                skill_name=skill_name,
                action=action,
                title=title,
                scenario_prompt=scenario_prompt,
                expected_checks=expected_checks,
                anti_patterns=anti_patterns,
                source_run_id=source_run_id,
                case_id=case_id,
                include_inactive=include_inactive,
            ),
        )

    @server.tool(annotations=STEP)
    def evaluate_proposal(
        ctx: Context,
        proposal_id: Annotated[str, Field(description="提案编号，如 SP-1")],
        mode: Annotated[EvalMode, Field(description="评估方式：holdout_review(留出案例回看) / replay(考题重放) / ab_compare(线上对比)")],
        verdict: Annotated[EvalVerdict, Field(description="评估结论：pass / warn / fail")],
        summary: Annotated[str, Field(description="评估总结：新版是否能避免历史问题、是否引入副作用")],
        holdout_run_ids: Annotated[
            list[str] | None, Field(description="用于回看验证的留出运行号（应与起草时的 evidence_run_ids 不重叠）")
        ] = None,
        case_results: Annotated[
            list[dict[str, Any]] | None, Field(description="逐条考题的通过情况，如 [{'case_id': 'EC-1', 'passed': true, 'note': '...'}]")
        ] = None,
        evaluator_model: Annotated[str, Field(description="可选：本次评审使用的模型名")] = "",
    ) -> dict[str, Any]:
        """记录对技能修改提案的独立评估结果。留出评审必须使用已结束且独立于起草证据的运行记录。"""
        return run_tx(
            ctx,
            lambda db, who: cultivation.evaluate_proposal(
                db,
                who,
                proposal_id=proposal_id,
                mode=mode,
                verdict=verdict,
                summary=summary,
                holdout_run_ids=holdout_run_ids,
                case_results=case_results,
                evaluator_model=evaluator_model,
            ),
        )
