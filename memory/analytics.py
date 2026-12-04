"""Skill health telemetry, version A/B comparison, and golden-workflow pattern mining."""

from collections import Counter, defaultdict
from datetime import timedelta
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.orm import Session

from memory.auth import Refused, iso, now
from memory.models import RunEvent, SkillEvalCase, SkillRecord, SkillSnapshot, WorkflowRun
from memory.skills_repo import describe_skill


def _run_skill_digest(run: WorkflowRun, skill_name: str) -> str:
    """Bucket reference-only reads under unknown."""
    for entry in run.skills_used or []:
        if entry.get("skill") == skill_name and entry.get("file", "SKILL.md") == "SKILL.md":
            digest = str(entry.get("digest") or "").strip()
            if digest and digest != "unknown":
                return digest
    return "unknown"


def _full_access(db: Session, run: WorkflowRun) -> bool:
    who = db.info.get("actor")
    return who is not None and (who.manages or who.id == run.actor_id)


def _bucket_stats(runs: list[WorkflowRun]) -> dict[str, Any]:
    total = len(runs)
    finished = [r for r in runs if r.status == "finished"]
    f_count = len(finished)
    successes = [r for r in finished if r.outcome == "success"]
    verified_golden = [r for r in successes if r.verified]
    first_pass = [
        r
        for r in successes
        if r.user_correction_count == 0 and r.retry_count == 0 and r.check_fail_count == 0
    ]
    durations = [r.duration_sec for r in finished if r.duration_sec is not None]

    def ratio(part: int, whole: int) -> float | None:
        return round(part / whole, 3) if whole else None

    def avg(values: list[int]) -> float | None:
        return round(sum(values) / len(values), 2) if values else None

    return {
        "run_count": total,
        "finished_count": f_count,
        "success_count": len(successes),
        "verified_golden_count": len(verified_golden),
        "first_pass_count": len(first_pass),
        "success_rate": ratio(len(successes), f_count),
        "first_pass_rate": ratio(len(first_pass), f_count),
        "avg_duration_sec": avg(durations),
        "avg_tool_calls": avg([r.tool_call_count for r in finished]),
        "avg_tool_errors": avg([r.tool_error_count for r in finished]),
        "avg_retries": avg([r.retry_count for r in finished]),
        "avg_user_corrections": avg([r.user_correction_count for r in finished]),
        "avg_frictions": avg([r.friction_count for r in finished]),
    }


def skill_health(db: Session, skill_name: str, *, days: int = 90) -> dict[str, Any]:
    """Compute per-version skill health, friction hotspots, and automatic version A/B comparison."""
    # Promotion uses the internal all-history view (days=0). Public routes require 1..365.
    if not 0 <= days <= 365:
        raise Refused("统计天数必须在 1 到 365 之间", 400)
    name = skill_name.strip()
    if not name:
        raise Refused("skill_name 不能为空", 400)

    stmt = select(WorkflowRun).where(WorkflowRun.status != "deleted", WorkflowRun.skills_used.contains([{"skill": name}]))
    first_seen = {}
    matched_runs = []
    cutoff = now() - timedelta(days=days) if days else None
    for run in db.scalars(stmt.order_by(WorkflowRun.started_at.desc())):
        digest = _run_skill_digest(run, name)
        first_seen[digest] = run.started_at
        if cutoff is None or run.started_at >= cutoff:
            matched_runs.append((run, digest))

    runs_only = [run for run, digest in matched_runs]
    details = [run for run in runs_only if run.verified or _full_access(db, run)]
    full_ids = {run.id for run in details if _full_access(db, run)}
    run_ids = [run.id for run in details]
    events = (
        db.scalars(select(RunEvent).where(RunEvent.run_id.in_(run_ids)).order_by(RunEvent.at.desc())).all()
        if run_ids
        else []
    )

    # Group runs by skill digest.
    by_digest: dict[str, list[WorkflowRun]] = defaultdict(list)
    digest_latest_at: dict[str, Any] = {}
    for run, digest in matched_runs:
        by_digest[digest].append(run)
        if digest not in digest_latest_at or run.started_at > digest_latest_at[digest]:
            digest_latest_at[digest] = run.started_at

    snapshots = db.scalars(
        select(SkillSnapshot).where(SkillSnapshot.skill_name == name).order_by(desc(SkillSnapshot.created_at))
    ).all()
    snapshot_tags = {snap.entry_digest: snap.version_tag for snap in snapshots}

    for snap in snapshots:
        digest = snap.entry_digest
        first_seen[digest] = min(first_seen.get(digest, snap.created_at), snap.created_at)
    ordered_digests = sorted(by_digest, key=lambda d: (first_seen[d], d), reverse=True)
    versions = [
        {
            "digest": digest,
            "version_tag": snapshot_tags.get(digest, ""),
            "latest_run_at": iso(digest_latest_at[digest]),
            "stats": _bucket_stats(by_digest[digest]),
        }
        for digest in ordered_digests
    ]

    # Version A/B comparison between latest two digests.
    version_comparison: dict[str, Any] | None = None
    known = [v for v in versions if v["digest"] != "unknown"]
    if len(known) >= 2:
        newer, older = known[:2]
        ns = newer["stats"]
        os_ = older["stats"]
        delta_success = (
            round(ns["success_rate"] - os_["success_rate"], 3)
            if ns["success_rate"] is not None and os_["success_rate"] is not None
            else None
        )
        delta_first_pass = (
            round(ns["first_pass_rate"] - os_["first_pass_rate"], 3)
            if ns["first_pass_rate"] is not None and os_["first_pass_rate"] is not None
            else None
        )
        delta_corrections = (
            round(ns["avg_user_corrections"] - os_["avg_user_corrections"], 2)
            if ns["avg_user_corrections"] is not None and os_["avg_user_corrections"] is not None
            else None
        )
        enough_samples = ns["finished_count"] >= 3 and os_["finished_count"] >= 3
        regression = bool(
            enough_samples
            and (
                (delta_success is not None and delta_success <= -0.15)
                or (delta_first_pass is not None and delta_first_pass <= -0.2)
                or (delta_corrections is not None and delta_corrections >= 0.5)
            )
        )
        version_comparison = {
            "newer_digest": newer["digest"],
            "newer_tag": newer["version_tag"],
            "older_digest": older["digest"],
            "older_tag": older["version_tag"],
            "newer_finished": ns["finished_count"],
            "older_finished": os_["finished_count"],
            "enough_samples": enough_samples,
            "delta_success_rate": delta_success,
            "delta_first_pass_rate": delta_first_pass,
            "delta_avg_user_corrections": delta_corrections,
            "regression_warning": regression,
        }

    # Friction hotspots and skill gaps.
    hotspot_counts: Counter[tuple[str, str]] = Counter()
    hotspot_examples: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
    skill_gaps: list[dict[str, Any]] = []
    for ev in events:
        if ev.kind == "tool_error" and ev.run_id not in full_ids:
            continue
        if ev.kind in ("friction", "user_correction", "workaround", "tool_error"):
            key = (ev.phase or "unspecified", ev.kind)
            hotspot_counts[key] += 1
            if len(hotspot_examples[key]) < 3 and ev.summary:
                hotspot_examples[key].append({"run_id": ev.run_id, "summary": ev.summary[:200]})
        if ev.kind == "skill_gap" and (ev.skill_name in (None, name)):
            gap = {"run_id": ev.run_id, "phase": ev.phase, "summary": ev.summary}
            if ev.run_id in full_ids:
                gap["at"] = iso(ev.at)
            skill_gaps.append(gap)

    feedback_items: list[dict[str, Any]] = []
    for run in details:
        fb = str((run.summary or {}).get("skill_feedback") or "").strip()
        if fb:
            feedback_items.append(
                {
                    "run_id": run.id,
                    "outcome": run.outcome,
                    "verified": bool(run.verified),
                    "feedback": fb,
                }
            )

    disk = describe_skill(name)
    record = db.get(SkillRecord, name)
    active_evals = len(
        db.scalars(
            select(SkillEvalCase.id).where(SkillEvalCase.skill_name == name, SkillEvalCase.active.is_(True))
        ).all()
    )

    return {
        "skill": name,
        "uri": f"memory://skills/{name}",
        "days": days,
        "on_disk": disk is not None,
        "current_digest": disk.version if disk else (record.current_digest if record else ""),
        "entry_lines": disk.entry_lines if disk else 0,
        "line_limit": record.line_limit if record else 500,
        "maturity": record.maturity if record else ("draft" if disk else "unregistered"),
        "snapshot_count": len(snapshots),
        "active_eval_cases": active_evals,
        "overall": _bucket_stats(runs_only),
        "versions": versions,
        "version_comparison": version_comparison,
        "friction_hotspots": [
            {
                "phase": phase,
                "kind": kind,
                "count": count,
                "examples": hotspot_examples[(phase, kind)],
            }
            for (phase, kind), count in hotspot_counts.most_common(10)
        ],
        "skill_gaps": skill_gaps[:20],
        "reflection_feedback": feedback_items[:20],
    }


def mine_workflow(
    db: Session,
    *,
    workflow_key: str | None = None,
    skill_name: str | None = None,
    limit: int = 30,
) -> dict[str, Any]:
    """Aggregate golden runs vs friction/failed contrast runs to produce low-noise material for SKILL drafting."""
    w_key = workflow_key.strip() if workflow_key else None
    s_name = skill_name.strip() if skill_name else None
    if not w_key and not s_name:
        raise Refused("请至少提供 workflow_key 或 skill_name 之一", 400)

    limit = max(1, min(int(limit), 100))
    stmt = (
        select(WorkflowRun)
        .where(WorkflowRun.status == "finished")
        .order_by(desc(WorkflowRun.verified), desc(WorkflowRun.started_at))
    )
    if w_key:
        stmt = stmt.where(WorkflowRun.workflow_key == w_key)

    if s_name:
        stmt = stmt.where(WorkflowRun.skills_used.contains([{"skill": s_name}]))
    matched = db.scalars(stmt.limit(limit)).all()
    counts = Counter("golden" if r.verified else "candidate" if r.outcome == "success" else "contrast" for r in matched)
    runs = [r for r in matched if r.verified or _full_access(db, r)]
    run_ids = [r.id for r in runs]
    events_by_run: dict[str, list[RunEvent]] = defaultdict(list)
    if run_ids:
        all_events = db.scalars(
            select(RunEvent).where(RunEvent.run_id.in_(run_ids)).order_by(RunEvent.seq.asc(), RunEvent.id.asc())
        ).all()
        for ev in all_events:
            events_by_run[ev.run_id].append(ev)

    golden_runs = [r for r in runs if r.verified]
    candidates = [r for r in runs if not r.verified and r.outcome == "success"]
    contrast_runs = [r for r in runs if not r.verified and r.outcome != "success"]

    # Sort golden runs: human-verified first, then check-passed, then newest.
    golden_runs.sort(
        key=lambda r: (
            1 if r.verified else 0,
            1 if (r.check_pass_count > 0 and r.check_fail_count == 0) else 0,
            r.started_at,
        ),
        reverse=True,
    )

    # Extract recurring phase backbone across successful runs.
    phase_run_freq: Counter[str] = Counter()
    phase_order_sum: defaultdict[str, int] = defaultdict(int)
    reusable_step_freq: Counter[str] = Counter()
    reusable_step_sources: defaultdict[str, list[str]] = defaultdict(list)
    golden_tool_freq: Counter[str] = Counter()

    for run in golden_runs:
        seen_phases: list[str] = []
        for ev in events_by_run[run.id]:
            if ev.phase and ev.phase not in ("start", "finish") and ev.phase not in seen_phases:
                seen_phases.append(ev.phase)
            if _full_access(db, run) and ev.tool_name and ev.ok is not False:
                golden_tool_freq[ev.tool_name] += 1
        for pos, phase in enumerate(seen_phases):
            phase_run_freq[phase] += 1
            phase_order_sum[phase] += pos

        for step in (run.summary or {}).get("reusable_steps") or []:
            cleaned = str(step).strip()
            if cleaned:
                reusable_step_freq[cleaned] += 1
                if run.id not in reusable_step_sources[cleaned]:
                    reusable_step_sources[cleaned].append(run.id)

    golden_count = len(golden_runs)
    backbone_phases = sorted(
        phase_run_freq.keys(),
        key=lambda p: (phase_order_sum[p] / phase_run_freq[p], -phase_run_freq[p]),
    )
    recurring_phases = [
        {
            "phase": phase,
            "seen_in_runs": phase_run_freq[phase],
            "coverage": round(phase_run_freq[phase] / golden_count, 2) if golden_count else 0.0,
        }
        for phase in backbone_phases
    ]

    # Collect friction/workaround/correction/skill_gap patterns from all matched runs.
    friction_patterns: list[dict[str, Any]] = []
    skill_gap_notes: list[dict[str, Any]] = []
    error_tools: Counter[str] = Counter()
    for run in runs:
        for ev in events_by_run[run.id]:
            if ev.kind in ("friction", "user_correction", "workaround"):
                friction_patterns.append(
                    {
                        "run_id": run.id,
                        "outcome": run.outcome,
                        "kind": ev.kind,
                        "phase": ev.phase,
                        "summary": ev.summary,
                    }
                )
            elif ev.kind == "skill_gap":
                skill_gap_notes.append(
                    {"run_id": run.id, "skill": ev.skill_name, "phase": ev.phase, "summary": ev.summary}
                )
            if _full_access(db, run) and ev.tool_name and (ev.ok is False or ev.kind == "tool_error"):
                error_tools[ev.tool_name] += 1

        fb = str((run.summary or {}).get("skill_feedback") or "").strip()
        if fb:
            skill_gap_notes.append({"run_id": run.id, "skill": s_name, "phase": "reflection", "summary": fb})
        ff = str((run.summary or {}).get("friction_and_fix") or "").strip()
        if ff:
            friction_patterns.append(
                {
                    "run_id": run.id,
                    "outcome": run.outcome,
                    "kind": "reflection_fix",
                    "phase": "reflection",
                    "summary": ff,
                }
            )

    # Suggest drafting vs holdout split to avoid overfitting (S5/S6).
    all_golden_ids = [r.id for r in golden_runs]
    if len(all_golden_ids) >= 3:
        holdout_count = max(1, len(all_golden_ids) // 3)
        suggested_holdout = all_golden_ids[:holdout_count]
        suggested_drafting = all_golden_ids[holdout_count:]
    else:
        suggested_holdout = []
        suggested_drafting = all_golden_ids

    disk = describe_skill(s_name) if s_name else None
    verified_count = sum(1 for r in golden_runs if r.verified)
    if golden_count < 2:
        recommended_action = "collect_more_samples"
        recommended_reason = "目前成功样本不足 2 条，建议先继续日常打点并确认至少 2~3 条黄金样本后再沉淀 SKILL。"
    elif s_name and disk is not None:
        recommended_action = "optimize_existing_skill"
        recommended_reason = f"已有 {golden_count} 条成功样本（其中 {verified_count} 条已人工确认），可基于摩擦点与技能反馈起草小步 Diff 提案。"
    else:
        recommended_action = "create_new_skill"
        recommended_reason = f"已有 {golden_count} 条成功样本，可从高频稳定步骤与可复用片段沉淀新的 SKILL 草案。"

    def _run_brief(r: WorkflowRun) -> dict[str, Any]:
        trust = "human_verified" if r.verified else ("check_passed" if r.check_pass_count > 0 else "self_reported")
        return {
            "id": r.id,
            "title": r.title,
            "outcome": r.outcome,
            "trust_tier": trust,
            "l0_one_liner": r.l0_one_liner,
            "user_correction_count": r.user_correction_count,
            "friction_count": r.friction_count,
            "retry_count": r.retry_count,
            "skills_used": r.skills_used,
            "reusable_steps": (r.summary or {}).get("reusable_steps") or [],
        }

    return {
        "query": {"workflow_key": w_key, "skill_name": s_name},
        "recommended_action": recommended_action,
        "recommended_reason": recommended_reason,
        "counts": {
            "total_finished": len(matched),
            "golden_success": counts["golden"],
            "candidate_success": counts["candidate"],
            "human_verified_golden": verified_count,
            "contrast_with_friction_or_failure": counts["contrast"],
        },
        "suggested_split": {
            "drafting_run_ids": suggested_drafting,
            "holdout_run_ids": suggested_holdout,
        },
        "recurring_phases": recurring_phases,
        "reusable_step_candidates": [
            {"step": step, "count": count, "run_ids": reusable_step_sources[step]}
            for step, count in reusable_step_freq.most_common(20)
        ],
        "common_tools": [{"tool": t, "count": c} for t, c in golden_tool_freq.most_common(12)],
        "error_prone_tools": [{"tool": t, "count": c} for t, c in error_tools.most_common(10)],
        "friction_patterns": friction_patterns[:25],
        "skill_gap_notes": skill_gap_notes[:25],
        "golden_runs": [_run_brief(r) for r in golden_runs[:12]],
        "candidate_runs": [_run_brief(r) for r in candidates[:12]],
        "contrast_runs": [_run_brief(r) for r in contrast_runs[:8]],
    }
