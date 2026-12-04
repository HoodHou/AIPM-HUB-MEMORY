"""Workflow telemetry runs, dual-channel event ingestion (MCP + Hooks), and L0/L1/L2 views."""

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, desc, func, select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from memory.auth import Actor, Refused, audit, iso, now
from memory.models import (
    EVENT_KINDS, EVENT_SOURCES, RUN_OUTCOMES, HookBatch, Member, RecordingPause, RunEvent, SkillProposal, WorkflowRun,
)
from memory.sanitize import find_secrets_in_payload, redact_payload

WORKFLOW_KEY_RE = re.compile(r"[A-Za-z0-9._:/-]{1,120}")
MAX_FILES_CHANGED = 200
MAX_TAGS = 30
MAX_EVENTS_BATCH = 100


def _next_run_id(db: Session) -> str:
    seq = db.scalar(text("SELECT nextval('workflow_run_seq')"))
    return f"MR-{seq}"


def _clean_list(items: list[str] | None, *, limit: int = 50, max_len: int = 200) -> list[str]:
    if not items:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in items:
        item = str(raw).strip()[:max_len]
        if item and item not in seen:
            seen.add(item)
            cleaned.append(item)
        if len(cleaned) >= limit:
            break
    return cleaned


def _merge_skills(existing: list[dict[str, Any]], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged = [dict(item) for item in existing]
    index = {
        (item.get("skill", ""), item.get("file", "SKILL.md"), item.get("digest", "")): pos
        for pos, item in enumerate(merged)
    }
    for entry in incoming:
        skill = str(entry.get("skill") or "").strip()
        if not skill:
            continue
        file = str(entry.get("file") or "SKILL.md").strip() or "SKILL.md"
        digest = str(entry.get("digest") or "").strip()
        source = str(entry.get("source") or "declared").strip()
        key = (skill, file, digest)
        if key in index:
            continue
        # Upgrade an earlier digest-less entry for the same skill/file if we now have its digest.
        if digest and (skill, file, "") in index:
            pos = index.pop((skill, file, ""))
            merged[pos] = {"skill": skill, "file": file, "digest": digest, "source": source}
            index[key] = pos
        else:
            index[key] = len(merged)
            merged.append({"skill": skill, "file": file, "digest": digest, "source": source})
    return merged


def _reject_secrets(payload: Any, *, field_hint: str = "输入内容") -> None:
    hits = find_secrets_in_payload(payload)
    if hits:
        raise Refused(
            f"{field_hint}中检测到疑似密钥或令牌（{', '.join(hits)}），已拒收。请先脱敏后再提交。",
            400,
        )


def _lock_member(db: Session, member_id: str) -> Member:
    return db.get(Member, member_id, with_for_update=True, populate_existing=True)


def _check_not_paused(db: Session, who: Actor, owner: str) -> None:
    if _lock_member(db, owner).recording_paused or who.recording_paused:
        raise Refused("你已暂停个人打点记录。如需恢复，请在网页工作台或设置中重新开启。", 403)


def _require_run(db: Session, run_id: str, *, include_deleted: bool = False) -> WorkflowRun:
    run = db.get(WorkflowRun, run_id.strip())
    if run is None or (not include_deleted and run.status == "deleted"):
        raise Refused(f"找不到工作流记录 {run_id}", 404)
    return run


def _can_write_run(who: Actor, run: WorkflowRun) -> bool:
    return run.actor_id == who.id or who.manages


def _next_event_seq(db: Session, run_id: str) -> int:
    current = db.scalar(select(func.max(RunEvent.seq)).where(RunEvent.run_id == run_id))
    return (current or 0) + 1


def _resolve_skill_entries(
    skills: list[str] | list[dict[str, Any]] | None,
    *,
    resolver: Any | None = None,
    source: str = "declared",
) -> list[dict[str, Any]]:
    if not skills:
        return []
    entries: list[dict[str, Any]] = []
    for item in skills:
        if isinstance(item, str):
            name = item.strip()
            file = "SKILL.md"
            digest = ""
        elif isinstance(item, dict):
            name = str(item.get("skill") or item.get("name") or "").strip()
            file = str(item.get("file") or "SKILL.md").strip() or "SKILL.md"
            digest = str(item.get("digest") or "").strip()
        else:
            continue
        if not name:
            continue
        if not digest and resolver is not None:
            digest = resolver(name, file) or ""
        entries.append({"skill": name, "file": file, "digest": digest, "source": source})
    return entries


def start_run(
    db: Session,
    who: Actor,
    *,
    title: str,
    workflow_key: str = "daily-workflow",
    goal: str = "",
    skills: list[str] | list[dict[str, Any]] | None = None,
    session_id: str = "",
    hub_task_id: str | None = None,
    hub_pipeline_id: str | None = None,
    hub_pipeline_step: str | None = None,
    hub_pipeline_revision: int | None = None,
    model: str = "",
    repo_name: str = "",
    tags: list[str] | None = None,
    skill_digest_resolver: Any | None = None,
) -> dict[str, Any]:
    _check_not_paused(db, who, who.id)
    title = title.strip()
    if not title:
        raise Refused("工作流标题不能为空", 400)
    workflow_key = (workflow_key or "daily-workflow").strip()
    if not WORKFLOW_KEY_RE.fullmatch(workflow_key):
        raise Refused("workflow_key 只能包含字母、数字和 . _ : / -，长度不超过 120", 400)
    goal = goal.strip()
    _reject_secrets([title, goal, tags, skills, workflow_key, session_id, hub_task_id, hub_pipeline_id,
                     hub_pipeline_step, model, repo_name, who.agent, who.machine], field_hint="工作流启动信息")

    resolved_skills = _resolve_skill_entries(skills, resolver=skill_digest_resolver, source="declared")
    sid = session_id.strip()[:160]
    run = None
    if who.via == "mcp":
        hook_runs = select(WorkflowRun).where(
            WorkflowRun.actor_id == who.id, WorkflowRun.status == "active", WorkflowRun.started_via == "hook")
        if sid:
            run = db.scalar(hook_runs.where(WorkflowRun.session_id == sid).order_by(WorkflowRun.started_at.desc()))
        elif who.machine:
            last_event = select(func.max(RunEvent.at)).where(RunEvent.run_id == WorkflowRun.id).scalar_subquery()
            run = db.scalar(hook_runs.where(WorkflowRun.machine == who.machine,
                last_event > now() - timedelta(minutes=30)).order_by(last_event.desc()).limit(1))
    if run is None:
        run = WorkflowRun(id=_next_run_id(db), actor_id=who.id, session_id=sid)
    fields = dict(
        started_via=who.via,
        workflow_key=workflow_key,
        title=title[:300],
        goal=goal[:2000],
        status="active",
        outcome="in_progress",
        hub_task_id=hub_task_id.strip()[:64] if hub_task_id else None,
        hub_pipeline_id=hub_pipeline_id.strip()[:64] if hub_pipeline_id else None,
        hub_pipeline_step=hub_pipeline_step.strip()[:120] if hub_pipeline_step else None,
        hub_pipeline_revision=hub_pipeline_revision,
        agent=who.agent[:200],
        model=model.strip()[:120],
        machine=who.machine[:200],
        repo_name=repo_name.strip()[:160],
        skills_used=_merge_skills(run.skills_used or [], resolved_skills),
        tags=_clean_list(tags, limit=MAX_TAGS, max_len=60),
    )
    for key, value in fields.items():
        setattr(run, key, value)
    db.add(run)
    db.flush()

    db.add(
        RunEvent(
            run_id=run.id,
            seq=_next_event_seq(db, run.id),
            source="mcp" if who.via == "mcp" else "human",
            kind="step",
            phase="start",
            summary=f"开始工作流：{run.title}",
            data={"workflow_key": run.workflow_key, "hub_task_id": run.hub_task_id},
        )
    )
    return run_view(db, run, layer="L0")


def _apply_event_counters(db: Session, run: WorkflowRun, event: RunEvent) -> None:
    data = event.data or {}
    deltas = {
        "tool_call_count": int(event.kind == "tool_call"),
        "tool_error_count": int(event.kind == "tool_error" or (event.kind == "tool_call" and event.ok is False)),
        "retry_count": int(event.kind in ("tool_call", "tool_error") and data.get("is_retry") is True),
        "user_correction_count": int(event.kind == "user_correction"),
        "friction_count": int(event.kind in ("user_correction", "friction", "workaround", "skill_gap")),
        "check_pass_count": int(event.kind == "check_pass"),
        "check_fail_count": int(event.kind == "check_fail"),
        "turn_count": int(event.kind == "step"),
    }
    delta = data.get("turn_delta")
    if type(delta) is int and delta > 0:
        deltas["turn_count"] = delta
    updates = {key: getattr(WorkflowRun, key) + n for key, n in deltas.items() if n}
    if updates:
        db.query(WorkflowRun).filter_by(id=run.id).update(updates, synchronize_session="fetch")

    if isinstance(event.data, dict):
        changed = event.data.get("files_changed")
        if isinstance(changed, list) and changed:
            run.files_changed = _clean_list([*run.files_changed, *changed], limit=MAX_FILES_CHANGED, max_len=260)

    if event.skill_name:
        run.skills_used = _merge_skills(
            run.skills_used,
            [
                {
                    "skill": event.skill_name,
                    "file": event.skill_file or "SKILL.md",
                    "digest": event.skill_digest or "",
                    "source": event.source,
                }
            ],
        )


def log_event(
    db: Session,
    who: Actor,
    *,
    run_id: str,
    kind: str,
    summary: str,
    phase: str = "",
    skill_name: str | None = None,
    skill_file: str | None = None,
    skill_digest: str | None = None,
    tool_name: str | None = None,
    ok: bool | None = None,
    duration_ms: int | None = None,
    data: dict[str, Any] | None = None,
    source: str | None = None,
    skill_digest_resolver: Any | None = None,
) -> dict[str, Any]:
    if kind not in EVENT_KINDS:
        raise Refused(f"事件类型必须是：{'、'.join(EVENT_KINDS)}", 400)
    src = source or ("mcp" if who.via == "mcp" else "human")
    if src not in EVENT_SOURCES:
        raise Refused(f"事件来源必须是：{'、'.join(EVENT_SOURCES)}", 400)
    run = _require_run(db, run_id)
    if not _can_write_run(who, run):
        raise Refused("只能给自己发起的工作流记录打点", 403)
    _check_not_paused(db, who, run.actor_id)
    db.refresh(run, with_for_update=True)
    if run.status != "active":
        raise Refused(f"工作流 {run.id} 已结束（状态：{run.status}），不能再追加打点", 409)

    clean_summary = summary.strip()[:1000]
    payload = data or {}
    if _json_size(payload) > 16 * 1024:
        raise Refused("事件 data 不能超过 16 KB", 413)
    _reject_secrets([summary, phase, payload, skill_name, skill_file, skill_digest, tool_name], field_hint="打点事件")

    s_name = skill_name.strip() if skill_name else None
    s_file = (skill_file.strip() if skill_file else "SKILL.md") if s_name else None
    s_digest = skill_digest.strip() if skill_digest else None
    if s_name and not s_digest and skill_digest_resolver is not None:
        s_digest = skill_digest_resolver(s_name, s_file or "SKILL.md") or None

    event = RunEvent(
        run_id=run.id,
        seq=_next_event_seq(db, run.id),
        source=src,
        kind=kind,
        phase=phase.strip()[:120],
        skill_name=s_name,
        skill_file=s_file,
        skill_digest=s_digest,
        tool_name=tool_name.strip()[:120] if tool_name else None,
        ok=ok,
        duration_ms=duration_ms if duration_ms is not None and duration_ms >= 0 else None,
        summary=clean_summary,
        data=payload,
    )
    db.add(event)
    _apply_event_counters(db, run, event)
    db.flush()
    return {
        "run_id": run.id,
        "event": event_view(event),
        "metrics": run_metrics(run),
    }


def _json_size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _event_time(value: Any, arrival: datetime) -> datetime:
    if value is None:
        return arrival
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo:
            return moment.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    raise Refused("事件 ts 必须是带时区的时间戳", 400)


def ingest_hook_events(
    db: Session,
    who: Actor,
    *,
    events: list[dict[str, Any]],
    batch_id: str | None = None,
    session_id: str = "",
    run_id: str | None = None,
    workflow_key: str = "daily-session",
    repo_name: str = "",
    auto_create: bool = True,
    skill_digest_resolver: Any | None = None,
) -> dict[str, Any]:
    """Accept sanitized local-hook telemetry without interrupting the host Agent."""
    member = _lock_member(db, who.id)
    dropped = {"accepted": 0, "paused": member.recording_paused, "run_id": None, "redacted": 0}
    if len(events) > MAX_EVENTS_BATCH:
        raise Refused(f"单次 Hook 上报不能超过 {MAX_EVENTS_BATCH} 条事件", 400)
    batch = dict(events=events, session_id=session_id, run_id=run_id, workflow_key=workflow_key,
                 repo_name=repo_name, batch_id=batch_id, auto_create=auto_create)
    if _json_size(batch) > 256 * 1024:
        raise Refused("单次 Hook 上报不能超过 256 KB", 413)
    if batch_id:
        if not re.fullmatch(r"[0-9a-fA-F]{32}", batch_id):
            raise Refused("batch_id 格式无效", 400)
        db.execute(delete(HookBatch).where(HookBatch.created_at < now() - timedelta(days=14)))
        receipt = db.scalar(insert(HookBatch).values(member_id=who.id, batch_id=batch_id.lower())
                            .on_conflict_do_nothing().returning(HookBatch.batch_id))
        if receipt is None:
            return dropped
    if member.recording_paused or not session_id.strip() or not events:
        return dropped
    batch["events"] = [
        dict(item, data={"truncated": True})
        if isinstance(item, dict) and _json_size(item.get("data")) > 16 * 1024 else item
        for item in events
    ]
    batch, total_redacted = redact_payload(batch)
    (agent, machine), header_hits = redact_payload([who.agent, who.machine])
    total_redacted += header_hits
    sid = batch["session_id"].strip()[:160]
    workflow_key = batch["workflow_key"]
    repo_name = batch["repo_name"]
    own = select(WorkflowRun).where(WorkflowRun.actor_id == who.id)
    if db.scalar(own.where(WorkflowRun.session_id == sid, WorkflowRun.status == "deleted").limit(1)):
        return dropped
    arrival = now()
    pauses = db.scalars(select(RecordingPause).where(RecordingPause.member_id == who.id)).all()
    timed_events = []
    for item in batch["events"]:
        if isinstance(item, dict):
            at = _event_time(item.get("ts"), arrival)
            if not any(p.started_at <= at and (p.ended_at is None or at < p.ended_at) for p in pauses):
                timed_events.append((at, item))
    if not timed_events:
        return dropped
    run = db.scalar(own.where(WorkflowRun.session_id == sid).order_by(desc(WorkflowRun.started_at)).limit(1))
    if run is not None and run.status == "finished":
        timed_events = [(at, item) for at, item in timed_events if run.finished_at and at > run.finished_at]
        if not timed_events:
            return dropped
        run = None
    if run is None and run_id:
        run = db.scalar(own.where(WorkflowRun.id == run_id, WorkflowRun.session_id == "", WorkflowRun.status == "active"))
    if run is None and machine:
        run = db.scalar(own.where(WorkflowRun.session_id == "", WorkflowRun.status == "active",
            WorkflowRun.started_via == "mcp", WorkflowRun.machine == machine,
            WorkflowRun.started_at >= arrival - timedelta(hours=12)).order_by(desc(WorkflowRun.started_at)).limit(1))
    if run is not None:
        run.session_id = sid
    if run is None:
        if not auto_create:
            return {"accepted": 0, "paused": False, "run_id": None, "redacted": 0, "matched": False}
        safe_key = workflow_key.strip() if workflow_key and WORKFLOW_KEY_RE.fullmatch(workflow_key.strip()) else "daily-session"
        run = WorkflowRun(
            id=_next_run_id(db),
            actor_id=who.id,
            session_id=sid,
            workflow_key=safe_key,
            title=f"自动采集会话（{repo_name.strip() or safe_key}）",
            status="active",
            outcome="in_progress",
            started_via="hook",
            agent=agent[:200],
            machine=machine[:200],
            repo_name=repo_name.strip()[:160],
        )
        db.add(run)
        db.flush()

    next_seq = _next_event_seq(db, run.id)
    accepted = 0
    for at, item in timed_events:
        kind = str(item.get("kind") or "tool_call").strip()
        if kind not in EVENT_KINDS:
            kind = "note"
        clean_summary = str(item.get("summary") or "").strip()[:1000]
        clean_data = item.get("data") if isinstance(item.get("data"), dict) else {}
        if _json_size(clean_data) > 16 * 1024:
            clean_data = {"truncated": True}

        s_name = str(item.get("skill_name") or "").strip() or None
        s_file = (str(item.get("skill_file") or "SKILL.md").strip() or "SKILL.md") if s_name else None
        s_digest = str(item.get("skill_digest") or "").strip() or None
        if s_name and not s_digest and skill_digest_resolver is not None:
            s_digest = skill_digest_resolver(s_name, s_file or "SKILL.md") or None

        ok_val = item.get("ok")
        ok_bool = ok_val if isinstance(ok_val, bool) else None
        dur = item.get("duration_ms")
        dur_int = int(dur) if isinstance(dur, (int, float)) and dur >= 0 else None

        ev = RunEvent(
            run_id=run.id,
            seq=next_seq,
            at=at,
            source="hook",
            kind=kind,
            phase=str(item.get("phase") or "").strip()[:120],
            skill_name=s_name,
            skill_file=s_file,
            skill_digest=s_digest,
            tool_name=str(item.get("tool_name") or "").strip()[:120] or None,
            ok=ok_bool,
            duration_ms=dur_int,
            summary=clean_summary,
            data=clean_data,
        )
        db.add(ev)
        _apply_event_counters(db, run, ev)
        next_seq += 1
        accepted += 1

    db.flush()
    return {
        "accepted": accepted,
        "paused": False,
        "run_id": run.id,
        "redacted": total_redacted,
        "metrics": run_metrics(run),
    }


def finish_run(
    db: Session,
    who: Actor,
    *,
    run_id: str,
    outcome: str,
    what_done: str,
    friction_and_fix: str = "",
    skill_feedback: str = "",
    reusable_steps: list[str] | None = None,
    open_issues: str = "",
    verification_evidence: str = "",
    l0_one_liner: str = "",
    files_changed: list[str] | None = None,
    skills_used: list[str] | list[dict[str, Any]] | None = None,
    tags: list[str] | None = None,
    duration_sec: int | None = None,
    skill_digest_resolver: Any | None = None,
) -> dict[str, Any]:
    run = _require_run(db, run_id)
    if not _can_write_run(who, run):
        raise Refused("只能结束自己发起的工作流记录", 403)
    _check_not_paused(db, who, run.actor_id)
    db.refresh(run, with_for_update=True)
    if run.status != "active":
        raise Refused(f"工作流 {run.id} 已经结束（状态：{run.status}）", 409)
    if outcome not in RUN_OUTCOMES or outcome == "in_progress":
        raise Refused("outcome 必须是 success、partial、failed 或 abandoned", 400)
    what_done = what_done.strip()
    if not what_done:
        raise Refused("请至少填写 what_done（本次完成了什么）", 400)

    reflection = {
        "what_done": what_done[:3000],
        "friction_and_fix": friction_and_fix.strip()[:3000],
        "skill_feedback": skill_feedback.strip()[:3000],
        "reusable_steps": _clean_list(reusable_steps, limit=30, max_len=400),
        "open_issues": open_issues.strip()[:2000],
        "verification_evidence": verification_evidence.strip()[:2000],
    }
    _reject_secrets([what_done, friction_and_fix, skill_feedback, reusable_steps, open_issues,
                     verification_evidence, l0_one_liner, files_changed, skills_used, tags], field_hint="收尾小结")

    finished = now()
    run.status = "finished"
    run.outcome = outcome
    run.finished_at = finished
    if duration_sec is not None and duration_sec >= 0:
        run.duration_sec = duration_sec
    elif run.started_at is not None:
        run.duration_sec = max(0, int((finished - run.started_at).total_seconds()))

    if files_changed:
        run.files_changed = _clean_list([*run.files_changed, *files_changed], limit=MAX_FILES_CHANGED, max_len=260)
    if skills_used:
        resolved = _resolve_skill_entries(skills_used, resolver=skill_digest_resolver, source="declared")
        run.skills_used = _merge_skills(run.skills_used, resolved)
    if tags:
        run.tags = _clean_list([*run.tags, *tags], limit=MAX_TAGS, max_len=60)

    run.summary = reflection
    one_liner = l0_one_liner.strip()[:240]
    if not one_liner:
        first_sentence = what_done.splitlines()[0].strip()[:140]
        one_liner = f"[{outcome}] {run.workflow_key}: {first_sentence}"[:240]
    run.l0_one_liner = one_liner

    db.add(
        RunEvent(
            run_id=run.id,
            seq=_next_event_seq(db, run.id),
            source="mcp" if who.via == "mcp" else "human",
            kind="step",
            phase="finish",
            ok=(outcome == "success"),
            summary=f"结束工作流（{outcome}）：{one_liner}",
            data={"has_verification_evidence": bool(reflection["verification_evidence"])},
        )
    )
    db.flush()
    next_step = ""
    skills = sorted({entry["skill"] for entry in run.skills_used})
    if skills:
        affected = set(db.scalars(select(RunEvent.skill_name).distinct().where(
            RunEvent.run_id == run.id, RunEvent.kind.in_(("skill_gap", "friction", "user_correction"))
        )))
        if affected or reflection["skill_feedback"]:
            if not reflection["skill_feedback"] and None not in affected:
                skills = [name for name in skills if name in affected]
            # A skill that already has a proposal waiting is left alone: one thing for the manager to read, not five.
            waiting = set(db.scalars(select(SkillProposal.skill_name).where(
                SkillProposal.skill_name.in_(skills), SkillProposal.status.in_(("draft", "evaluated", "approved")))))
            skills = [name for name in skills if name not in waiting]
            if skills:
                next_step = (f"这次用到的技能 {', '.join(skills)} 有卡点或反馈。问题出在技能本身（缺步骤、说法含糊、已过时）时，"
                             f"调用 skill_health，再用 propose_skill_change 起草绑定 {run.id} 的小步 optimize 提案并用 evaluate_proposal 评估，"
                             "把提案编号告知用户，由管理者在网页确认；与技能无关就不用起草。")
    elif outcome == "success" and run.workflow_key not in ("daily-workflow", "daily-session"):
        successes, golden = db.execute(select(func.count(), func.count().filter(WorkflowRun.verified)).where(
            WorkflowRun.status == "finished", WorkflowRun.outcome == "success",
            WorkflowRun.workflow_key == run.workflow_key)).one()
        if successes >= 3 and not _create_drafted(db, run.workflow_key):
            next_step = (f"{run.workflow_key} 已成功完成 {successes} 次，其中 {golden} 次已确认黄金样本，还没有对应的技能。"
                         "请调用 mine_workflow 并用 propose_skill_change 起草 create 提案，告知用户编号以供管理者网页确认。")
    return {**run_view(db, run, layer="L1"), "next": next_step}


def _create_drafted(db: Session, workflow_key: str) -> bool:
    """Someone already drafted a new skill from this kind of work (waiting, adopted or turned down): do not ask again."""
    evidence = {
        run_id
        for ids in db.scalars(select(SkillProposal.evidence_run_ids).where(
            SkillProposal.kind == "create", SkillProposal.status != "rolled_back"))
        for run_id in ids or []
    }
    return bool(evidence) and db.scalar(select(WorkflowRun.id).where(
        WorkflowRun.id.in_(evidence), WorkflowRun.workflow_key == workflow_key).limit(1)) is not None


def verify_run(
    db: Session,
    who: Actor,
    *,
    run_id: str,
    verified: bool = True,
    note: str = "",
    outcome: str | None = None,
) -> dict[str, Any]:
    """Human confirmation that a finished run is a trustworthy Golden Run (or unverify it)."""
    run = _require_run(db, run_id)
    if who.via != "web":
        raise Refused("请在网页确认黄金样本", 403)
    db.refresh(run, with_for_update=True)
    if run.status != "finished":
        raise Refused("只能确认已结束的工作流记录", 409)
    if not _can_write_run(who, run):
        raise Refused("只有发起人本人或管理者可以确认黄金样本", 403)
    if outcome is not None:
        if outcome not in ("success", "partial", "failed", "abandoned"):
            raise Refused("outcome 必须是 success、partial、failed 或 abandoned", 400)
        run.outcome = outcome
    if verified and run.outcome != "success":
        raise Refused("只有 outcome 为 success 的工作流才能标为黄金样本", 409)
    run.verified = bool(verified)
    run.verified_by = who.id if verified else None
    run.verified_at = now() if verified else None
    run.verification_note = note.strip()[:500]
    audit(
        db,
        who,
        "run.verified" if verified else "run.unverified",
        "run",
        run.id,
        note=run.verification_note,
        data={"outcome": run.outcome},
    )
    return run_view(db, run, layer="L1")


def delete_run(db: Session, who: Actor, *, run_id: str, reason: str = "") -> dict[str, Any]:
    """R8 privacy right: owner (or admin) can delete their run and wipe its detailed content."""
    run = _require_run(db, run_id)
    if run.actor_id != who.id and not who.admin:
        raise Refused("只能删除自己的工作流记录，或由管理员处理", 403)
    _lock_member(db, run.actor_id)
    db.refresh(run, with_for_update=True)
    run.title = "（已删除）"
    run.goal = run.machine = run.repo_name = run.verification_note = ""
    run.tags = []
    run.skills_used = []
    run.status = "deleted"
    run.verified = False
    run.summary = {}
    run.l0_one_liner = ""
    run.files_changed = []
    db.query(RunEvent).filter(RunEvent.run_id == run.id).delete()
    audit(db, who, "run.deleted", "run", run.id, note=reason.strip()[:300])
    return {"id": run.id, "status": "deleted"}


def list_runs(
    db: Session,
    who: Actor,
    *,
    workflow_key: str | None = None,
    skill_name: str | None = None,
    skill_digest: str | None = None,
    outcome: str | None = None,
    status: str | None = None,
    verified_only: bool = False,
    hub_task_id: str | None = None,
    mine: bool = False,
    limit: int = 30,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 100))
    stmt = select(WorkflowRun).where(WorkflowRun.status != "deleted")
    if not who.manages:
        stmt = stmt.where((WorkflowRun.actor_id == who.id) | WorkflowRun.verified)
    if mine:
        stmt = stmt.where(WorkflowRun.actor_id == who.id)
    if workflow_key:
        stmt = stmt.where(WorkflowRun.workflow_key == workflow_key.strip())
    if outcome:
        stmt = stmt.where(WorkflowRun.outcome == outcome.strip())
    if status:
        stmt = stmt.where(WorkflowRun.status == status.strip())
    if verified_only:
        stmt = stmt.where(WorkflowRun.verified.is_(True))
    if hub_task_id:
        stmt = stmt.where(WorkflowRun.hub_task_id == hub_task_id.strip())

    if skill_name:
        entry = {"skill": skill_name.strip()}
        if skill_digest:
            entry["digest"] = skill_digest.strip()
        stmt = stmt.where(WorkflowRun.skills_used.contains([entry]))
    rows = db.scalars(stmt.order_by(desc(WorkflowRun.started_at)).limit(limit)).all()
    return [run_view(db, row, layer="L0") for row in rows[:limit]]


def get_run(db: Session, who: Actor, run_id: str, *, layer: str = "L1") -> dict[str, Any]:
    if layer not in ("L0", "L1", "L2"):
        raise Refused("layer 必须是 L0、L1 或 L2", 400)
    run = _require_run(db, run_id)
    if not _can_write_run(who, run):
        if not run.verified:
            raise Refused(f"找不到工作流记录 {run_id}", 404)
        if layer == "L2":
            layer = "L1"
    return run_view(db, run, layer=layer)


def run_metrics(run: WorkflowRun) -> dict[str, Any]:
    return {
        "duration_sec": run.duration_sec,
        "turn_count": run.turn_count,
        "tool_call_count": run.tool_call_count,
        "tool_error_count": run.tool_error_count,
        "retry_count": run.retry_count,
        "user_correction_count": run.user_correction_count,
        "friction_count": run.friction_count,
        "check_pass_count": run.check_pass_count,
        "check_fail_count": run.check_fail_count,
        "first_pass": bool(
            run.outcome == "success"
            and run.user_correction_count == 0
            and run.retry_count == 0
            and run.check_fail_count == 0
        ),
    }


def event_view(event: RunEvent) -> dict[str, Any]:
    return {
        "id": event.id,
        "seq": event.seq,
        "at": iso(event.at),
        "source": event.source,
        "kind": event.kind,
        "phase": event.phase,
        "skill_name": event.skill_name,
        "skill_file": event.skill_file,
        "skill_digest": event.skill_digest,
        "tool_name": event.tool_name,
        "ok": event.ok,
        "duration_ms": event.duration_ms,
        "summary": event.summary,
        "data": event.data or {},
    }


def run_view(db: Session, run: WorkflowRun, *, layer: str = "L0") -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": run.id,
        "uri": f"memory://runs/{run.workflow_key}/{run.id}",
        "layer": layer,
        "actor_id": run.actor_id,
        "session_id": run.session_id,
        "workflow_key": run.workflow_key,
        "title": run.title,
        "goal": run.goal,
        "status": run.status,
        "outcome": run.outcome,
        "verified": bool(run.verified),
        "verified_by": run.verified_by,
        "verified_at": iso(run.verified_at),
        "verification_note": run.verification_note,
        "hub": {
            "task_id": run.hub_task_id,
            "pipeline_id": run.hub_pipeline_id,
            "pipeline_step": run.hub_pipeline_step,
            "pipeline_revision": run.hub_pipeline_revision,
        },
        "agent": run.agent,
        "model": run.model,
        "machine": run.machine,
        "repo_name": run.repo_name,
        "started_at": iso(run.started_at),
        "finished_at": iso(run.finished_at),
        "skills_used": list(run.skills_used or []),
        "tags": list(run.tags or []),
        "metrics": run_metrics(run),
        "l0_one_liner": run.l0_one_liner,
    }
    if layer == "L0":
        return base

    events = db.scalars(
        select(RunEvent).where(RunEvent.run_id == run.id).order_by(RunEvent.seq.asc(), RunEvent.id.asc())
    ).all()
    phases: list[str] = []
    frictions: list[dict[str, Any]] = []
    skill_gaps: list[dict[str, Any]] = []
    checks: list[dict[str, Any]] = []
    for ev in events:
        if ev.phase and (not phases or phases[-1] != ev.phase):
            phases.append(ev.phase)
        if ev.kind in ("friction", "user_correction", "workaround"):
            frictions.append({"seq": ev.seq, "kind": ev.kind, "phase": ev.phase, "summary": ev.summary})
        elif ev.kind == "skill_gap":
            skill_gaps.append({"seq": ev.seq, "skill": ev.skill_name, "phase": ev.phase, "summary": ev.summary})
        elif ev.kind in ("check_pass", "check_fail"):
            checks.append({"seq": ev.seq, "kind": ev.kind, "phase": ev.phase, "summary": ev.summary})

    base["files_changed"] = list(run.files_changed or [])
    base["summary"] = dict(run.summary or {})
    base["trajectory_digest"] = {
        "event_count": len(events),
        "phases": phases,
        "frictions": frictions,
        "skill_gaps": skill_gaps,
        "checks": checks,
    }
    if layer == "L1":
        return base

    base["events"] = [event_view(ev) for ev in events]
    return base
