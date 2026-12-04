"""Skill cultivation lifecycle: proposals, static guardrails, eval cases, apply, rollback, promotion, and vault export."""

import json
from typing import Any

from sqlalchemy import desc, select, text
from sqlalchemy.orm import Session

from memory.analytics import skill_health
from memory.auth import Actor, Refused, audit, iso, now
from memory.models import (
    EVAL_MODES,
    EVAL_VERDICTS,
    PROPOSAL_KINDS,
    SKILL_MATURITIES,
    ProposalEvaluation,
    SkillEvalCase,
    SkillProposal,
    SkillRecord,
    SkillSnapshot,
    WorkflowRun,
)
from memory.sanitize import find_hardcoding_warnings, find_secrets, find_secrets_in_payload
from memory.skills_repo import (
    ENTRY,
    MAX_FILE,
    bundle_digest,
    bundle_for_files,
    library_dir,
    validate_change_paths,
    compute_unified_diff,
    copy_skill_to_publish,
    describe_skill,
    list_disk_skills,
    parse_front_matter,
    parse_tags,
    publish_dir,
    read_skill_bundle,
    validate_rel_path,
    validate_skill_name,
    version_of_text,
    write_skill_bundle,
)

DEFAULT_LINE_LIMIT = 500


def _next_proposal_id(db: Session) -> str:
    seq = db.scalar(text("SELECT nextval('skill_proposal_seq')"))
    return f"SP-{seq}"


def _next_eval_id(db: Session) -> str:
    seq = db.scalar(text("SELECT nextval('skill_eval_case_seq')"))
    return f"EC-{seq}"


def _ensure_skill_record(db: Session, skill_name: str, *, owner_id: str | None = None) -> SkillRecord:
    record = db.get(SkillRecord, skill_name)
    disk = describe_skill(skill_name)
    if record is None:
        record = SkillRecord(
            name=skill_name,
            title=skill_name,
            description=disk.description if disk else "",
            maturity="draft",
            current_digest=disk.version if disk else "",
            owner_id=owner_id,
            tags=list(disk.tags) if disk else [],
            line_limit=DEFAULT_LINE_LIMIT,
        )
        db.add(record)
        db.flush()
    elif disk is not None:
        record.description = disk.description or record.description
        record.current_digest = disk.version
        if disk.tags:
            record.tags = list(disk.tags)
    return record


def _next_version_tag(db: Session, skill_name: str) -> str:
    count = len(db.scalars(select(SkillSnapshot.id).where(SkillSnapshot.skill_name == skill_name)).all())
    return f"v{count + 1}"


def _snapshot_bundle(
    db: Session,
    who: Actor,
    skill_name: str,
    bundle: dict[str, dict[str, Any]],
    *,
    proposal_id: str | None = None,
    note: str = "",
) -> SkillSnapshot:
    entry_digest = bundle[ENTRY]["digest"]
    digest = bundle_digest(bundle)
    existing = db.scalar(
        select(SkillSnapshot)
        .where(
            SkillSnapshot.skill_name == skill_name,
            SkillSnapshot.bundle_digest == digest,
            SkillSnapshot.proposal_id == proposal_id,
        )
        .order_by(desc(SkillSnapshot.id))
    )
    if existing is not None and existing.files == bundle:
        return existing
    snap = SkillSnapshot(
        skill_name=skill_name,
        version_tag=_next_version_tag(db, skill_name),
        entry_digest=entry_digest,
        bundle_digest=digest,
        files=bundle,
        proposal_id=proposal_id,
        note=note[:500],
        created_by=who.id,
    )
    db.add(snap)
    db.flush()
    return snap


def evaluate_guardrails(
    skill_name: str,
    kind: str,
    current_files: dict[str, str],
    final_files: dict[str, str],
    evidence_runs: list[WorkflowRun],
    *,
    line_limit: int = DEFAULT_LINE_LIMIT,
) -> dict[str, Any]:
    """Static safety & reusability guardrails preventing secret leaks, bloat, and ungrounded rewrites."""
    errors: list[str] = []
    warnings: list[str] = []

    if not evidence_runs:
        errors.append("必须绑定至少 1 条真实存在的运行记录（evidence_run_ids）作为修改依据")

    entry_text = final_files.get(ENTRY, "")
    if not entry_text.strip():
        errors.append("技能最终文件集合必须包含非空的 SKILL.md")
        entry_lines = 0
    else:
        entry_lines = len(entry_text.splitlines())
        if entry_lines > line_limit:
            errors.append(f"SKILL.md 共 {entry_lines} 行，超过篇幅上限 {line_limit} 行，请将细节拆入 references/")
        fm = parse_front_matter(entry_text)
        if not fm.get("description"):
            errors.append("SKILL.md 开头 YAML frontmatter 缺少 description 触发说明")
        if fm.get("name") and fm["name"] != skill_name:
            errors.append(f"SKILL.md frontmatter 的 name ({fm['name']}) 与技能目录名 ({skill_name}) 不一致")

    # Only what this change writes is judged: an old file the scan dislikes must not block every later change.
    for rel_path, content in final_files.items():
        if content == current_files.get(rel_path):
            continue
        secret_hits = find_secrets(content)
        if secret_hits:
            errors.append(f"文件 {rel_path} 疑似包含密钥或令牌（{', '.join(secret_hits)}），已拦截")
        if not rel_path.startswith("evals/"):
            for warn in find_hardcoding_warnings(content):
                warnings.append(f"[{rel_path}] {warn}")

    old_entry_lines = len((current_files.get(ENTRY) or "").splitlines())
    delta_lines = entry_lines - old_entry_lines
    diff_text, diff_stats = compute_unified_diff(current_files, final_files)
    if kind in ("optimize", "prune") and diff_stats["changed_files"] == 0:
        errors.append("拟议改动与当前磁盘技能内容完全一致，没有实际变更")

    if kind == "prune" and delta_lines >= 0:
        warnings.append(f"精简提案（prune）未减少 SKILL.md 行数（变化：{delta_lines:+d} 行）")

    if kind == "optimize" and old_entry_lines >= 20:
        churn = diff_stats["added_lines"] + diff_stats["removed_lines"]
        if churn > old_entry_lines * 1.2:
            warnings.append(
                f"本次改动幅度较大（+{diff_stats['added_lines']}/-{diff_stats['removed_lines']} 行），建议拆成更小的增量修改（避免整篇重写）"
            )

    verified_count = sum(1 for run in evidence_runs if run.verified)
    if evidence_runs and verified_count == 0:
        warnings.append("依据的记录还没有人确认为黄金样本，采纳前先到「记录」里确认")

    return {
        "passed": len(errors) == 0,
        "errors": errors,
        "warnings": warnings,
        "stats": {
            "skill_md_lines": entry_lines,
            "old_skill_md_lines": old_entry_lines,
            "delta_lines": delta_lines,
            "line_limit": line_limit,
            "verified_evidence_count": verified_count,
            **diff_stats,
        },
        "diff_preview_len": len(diff_text),
    }


def list_skills(db: Session) -> list[dict[str, Any]]:
    disk_map = {item.name: item for item in list_disk_skills()}
    db_records = {row.name: row for row in db.scalars(select(SkillRecord)).all()}
    all_names = sorted(set(disk_map) | set(db_records))

    runs = db.scalars(select(WorkflowRun).where(WorkflowRun.status != "deleted")).all()
    run_counts: dict[str, int] = {}
    golden_counts: dict[str, int] = {}
    for run in runs:
        seen_in_run: set[str] = set()
        for entry in run.skills_used or []:
            s_name = str(entry.get("skill") or "").strip()
            if s_name and s_name not in seen_in_run:
                seen_in_run.add(s_name)
                run_counts[s_name] = run_counts.get(s_name, 0) + 1
                if run.outcome == "success" and run.verified:
                    golden_counts[s_name] = golden_counts.get(s_name, 0) + 1

    eval_rows = db.scalars(select(SkillEvalCase).where(SkillEvalCase.active.is_(True))).all()
    eval_counts: dict[str, int] = {}
    for row in eval_rows:
        eval_counts[row.skill_name] = eval_counts.get(row.skill_name, 0) + 1

    open_proposals = db.scalars(
        select(SkillProposal).where(SkillProposal.status.in_(("draft", "evaluated", "approved")))
    ).all()
    proposal_counts: dict[str, int] = {}
    for prop in open_proposals:
        proposal_counts[prop.skill_name] = proposal_counts.get(prop.skill_name, 0) + 1

    items: list[dict[str, Any]] = []
    for name in all_names:
        disk = disk_map.get(name)
        rec = db_records.get(name)
        items.append(
            {
                "name": name,
                "uri": f"memory://skills/{name}",
                "on_disk": disk is not None,
                "description": (disk.description if disk else "") or (rec.description if rec else ""),
                "tags": list(disk.tags) if disk else (list(rec.tags) if rec else []),
                "files": list(disk.files) if disk else [],
                "current_digest": disk.version if disk else (rec.current_digest if rec else ""),
                "entry_lines": disk.entry_lines if disk else 0,
                "line_limit": rec.line_limit if rec else DEFAULT_LINE_LIMIT,
                "maturity": rec.maturity if rec else "draft",
                "run_count": run_counts.get(name, 0),
                "verified_golden_count": golden_counts.get(name, 0),
                "active_eval_cases": eval_counts.get(name, 0),
                "open_proposals": proposal_counts.get(name, 0),
                "published_at": iso(rec.published_at) if rec else None,
            }
        )
    return items


def propose_skill_change(
    db: Session,
    who: Actor,
    *,
    skill_name: str,
    kind: str,
    title: str,
    rationale: str,
    proposed_files: dict[str, str],
    evidence_run_ids: list[str],
    change_items: list[dict[str, Any]] | None = None,
    deleted_files: list[str] | None = None,
) -> dict[str, Any]:
    name = validate_skill_name(skill_name)
    if kind not in PROPOSAL_KINDS:
        raise Refused(f"提案类型 kind 必须是：{'、'.join(PROPOSAL_KINDS)}", 400)
    title = title.strip()
    if not title:
        raise Refused("提案标题不能为空", 400)
    if not proposed_files and not deleted_files:
        raise Refused("请至少提供一个拟修改/新增的文件（proposed_files）或拟删除文件", 400)

    if len(proposed_files) + len(deleted_files or []) > 20:
        raise Refused("每份提案最多可改动 20 个文件", 413)
    sizes = [len(content.encode("utf-8")) for content in proposed_files.values()]
    if any(size > MAX_FILE for size in sizes) or sum(sizes) > 1024 * 1024:
        raise Refused("提案单文件上限为 512 KB，总量上限为 1 MB", 413)
    if find_secrets_in_payload([proposed_files, deleted_files or [], title, rationale, change_items or []]):
        raise Refused("提案内容检测到疑似密钥，请先脱敏", 400)
    if any("\x00" in content for content in proposed_files.values()):
        raise Refused("提案只能写入文本文件", 400)
    folder = library_dir() / name
    if kind == "create" and (folder.exists() or folder.is_symlink()):
        raise Refused(f"技能目录 {name} 已存在", 409)
    current_bundle = read_skill_bundle(name)
    validate_change_paths(folder, [*proposed_files, *(deleted_files or [])], current_bundle)

    clean_proposed: dict[str, str] = {}
    for rel, content in proposed_files.items():
        clean_proposed[validate_rel_path(rel)] = str(content)
    clean_deleted = [validate_rel_path(rel) for rel in (deleted_files or [])]

    # Verify all bound evidence runs exist and are not deleted.
    unique_evidence = list(dict.fromkeys(rid.strip() for rid in evidence_run_ids if rid and rid.strip()))
    evidence_runs = (
        db.scalars(
            select(WorkflowRun).where(WorkflowRun.id.in_(unique_evidence), WorkflowRun.status != "deleted")
        ).all()
        if unique_evidence
        else []
    )
    found_ids = {r.id for r in evidence_runs}
    missing = [rid for rid in unique_evidence if rid not in found_ids]
    if missing:
        raise Refused(f"以下证据运行号不存在或已删除：{', '.join(missing)}", 404)

    current_files = {rel: meta["content"] for rel, meta in current_bundle.items()}
    if kind in ("optimize", "prune") and ENTRY not in current_files:
        raise Refused(f"技能 {name} 尚未存在，请改用 kind='create'", 404)

    final_files = dict(current_files)
    for rel in clean_deleted:
        final_files.pop(rel, None)
    final_files.update(clean_proposed)

    record = _ensure_skill_record(db, name, owner_id=who.id)
    guardrails = evaluate_guardrails(
        name,
        kind,
        current_files,
        final_files,
        evidence_runs,
        line_limit=record.line_limit or DEFAULT_LINE_LIMIT,
    )
    diff_text, _ = compute_unified_diff(current_files, final_files)

    proposal = SkillProposal(
        id=_next_proposal_id(db),
        skill_name=name,
        kind=kind,
        title=title[:300],
        rationale=rationale.strip()[:4000],
        base_files={rel: meta["digest"] for rel, meta in current_bundle.items()},
        base_digest=current_bundle[ENTRY]["digest"] if ENTRY in current_bundle else "",
        proposed_files=clean_proposed,
        deleted_files=clean_deleted,
        diff_text=diff_text,
        evidence_run_ids=unique_evidence,
        change_items=list(change_items or []),
        guardrail_report=guardrails,
        status="draft",
        created_by=who.id,
        created_via=who.via,
        created_agent=who.agent[:200],
    )
    db.add(proposal)
    db.flush()
    audit(
        db,
        who,
        "proposal.created",
        "proposal",
        proposal.id,
        note=proposal.title,
        data={"skill": name, "kind": kind, "guardrails_passed": guardrails["passed"]},
    )
    return proposal_view(db, proposal)


def list_proposals(
    db: Session,
    *,
    skill_name: str | None = None,
    status: str | None = None,
    limit: int = 30,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), 100))
    stmt = select(SkillProposal).order_by(desc(SkillProposal.created_at))
    if skill_name:
        stmt = stmt.where(SkillProposal.skill_name == skill_name.strip())
    if status:
        stmt = stmt.where(SkillProposal.status == status.strip())
    rows = db.scalars(stmt.limit(limit)).all()
    return [proposal_view(db, row) for row in rows]


def _evals_text(db: Session, name: str) -> str:
    cases = db.scalars(select(SkillEvalCase).where(
        SkillEvalCase.skill_name == name, SkillEvalCase.active.is_(True)
    ).order_by(SkillEvalCase.id))
    return json.dumps([eval_case_view(case) for case in cases], ensure_ascii=False, indent=2) + "\n"


def get_proposal(db: Session, proposal_id: str, *, sync_evals_file: bool = False) -> dict[str, Any]:
    proposal = db.get(SkillProposal, proposal_id.strip())
    if proposal is None:
        raise Refused(f"找不到提案 {proposal_id}", 404)
    view = proposal_view(db, proposal)
    if sync_evals_file and proposal.status in ("draft", "evaluated", "approved"):
        current = {rel: meta["content"] for rel, meta in read_skill_bundle(proposal.skill_name).items()}
        changes = {**proposal.proposed_files, "evals/cases.json": _evals_text(db, proposal.skill_name)}
        final = {rel: content for rel, content in current.items() if rel not in proposal.deleted_files}
        view["proposed_files"] = sorted(changes)
        view["diff_text"], _ = compute_unified_diff(current, {**final, **changes})
    return view


def manage_eval_cases(
    db: Session,
    who: Actor,
    *,
    skill_name: str,
    action: str = "list",
    title: str = "",
    scenario_prompt: str = "",
    expected_checks: list[str] | None = None,
    anti_patterns: list[str] | None = None,
    source_run_id: str | None = None,
    case_id: str | None = None,
    include_inactive: bool = False,
) -> dict[str, Any]:
    name = validate_skill_name(skill_name)
    if action == "list":
        stmt = select(SkillEvalCase).where(SkillEvalCase.skill_name == name).order_by(SkillEvalCase.created_at.asc())
        if not include_inactive:
            stmt = stmt.where(SkillEvalCase.active.is_(True))
        rows = db.scalars(stmt).all()
        return {"skill": name, "cases": [eval_case_view(r) for r in rows]}

    if action == "add":
        title = title.strip()
        scenario_prompt = scenario_prompt.strip()
        checks = [str(c).strip() for c in (expected_checks or []) if str(c).strip()]
        antis = [str(a).strip() for a in (anti_patterns or []) if str(a).strip()]
        if not title or not scenario_prompt or not checks:
            raise Refused("新增考题必须提供 title、scenario_prompt 和至少一条 expected_checks", 400)
        hits = find_secrets_in_payload({"title": title, "prompt": scenario_prompt, "checks": checks, "antis": antis})
        if hits:
            raise Refused(f"考题内容检测到疑似密钥（{', '.join(hits)}），请脱敏后再保存", 400)
        if source_run_id:
            src = db.get(WorkflowRun, source_run_id.strip())
            if src is None or src.status == "deleted":
                raise Refused(f"来源运行记录 {source_run_id} 不存在", 404)
        _ensure_skill_record(db, name, owner_id=who.id)
        case = SkillEvalCase(
            id=_next_eval_id(db),
            skill_name=name,
            title=title[:200],
            scenario_prompt=scenario_prompt[:4000],
            expected_checks=checks[:30],
            anti_patterns=antis[:20],
            source_run_id=source_run_id.strip() if source_run_id else None,
            verified_by=who.id if who.manages and who.via == "web" else None,
            active=True,
        )
        db.add(case)
        db.flush()
        audit(db, who, "eval_case.added", "eval_case", case.id, note=case.title, data={"skill": name})
        return {"skill": name, "case": eval_case_view(case)}

    if action in ("verify", "deactivate"):
        if action == "verify":
            _require_manager(who)
        if not case_id:
            raise Refused("操作考题必须提供 case_id", 400)
        case = db.get(SkillEvalCase, case_id.strip())
        if case is None or case.skill_name != name:
            raise Refused(f"技能 {name} 下找不到考题 {case_id}", 404)
        if action == "verify":
            case.verified_by = who.id
            audit(db, who, "eval_case.verified", "eval_case", case.id, data={"skill": name})
            return {"skill": name, "case": eval_case_view(case)}
        if case.verified_by:
            _require_manager(who)
        case.active = False
        audit(db, who, "eval_case.deactivated", "eval_case", case.id, data={"skill": name})
        return {"skill": name, "case": eval_case_view(case)}

    raise Refused("action 必须是 list、add 或 deactivate", 400)


def evaluate_proposal(
    db: Session,
    who: Actor,
    *,
    proposal_id: str,
    mode: str,
    verdict: str,
    summary: str,
    holdout_run_ids: list[str] | None = None,
    case_results: list[dict[str, Any]] | None = None,
    evaluator_model: str = "",
) -> dict[str, Any]:
    proposal = db.get(SkillProposal, proposal_id.strip(), with_for_update=True, populate_existing=True)
    if proposal is None:
        raise Refused(f"找不到提案 {proposal_id}", 404)
    if mode not in EVAL_MODES:
        raise Refused(f"评估模式 mode 必须是：{'、'.join(EVAL_MODES)}", 400)
    if verdict not in EVAL_VERDICTS:
        raise Refused(f"评估结论 verdict 必须是：{'、'.join(EVAL_VERDICTS)}", 400)
    summary = summary.strip()
    if not summary:
        raise Refused("评估摘要 summary 不能为空", 400)

    clean_holdouts = list(dict.fromkeys(rid.strip() for rid in (holdout_run_ids or [])))
    if clean_holdouts:
        finished = set(db.scalars(select(WorkflowRun.id).where(
            WorkflowRun.id.in_(clean_holdouts), WorkflowRun.status == "finished"
        )))
        if set(clean_holdouts) - finished:
            raise Refused("留出样本必须是已完成的运行记录", 400)
    overlap = set(clean_holdouts) & set(proposal.evidence_run_ids or [])
    if overlap and mode == "holdout_review":
        raise Refused("留出样本不能与提案证据重复", 400)
    overlap_warning = bool(overlap)

    evaluation = ProposalEvaluation(
        proposal_id=proposal.id,
        mode=mode,
        verdict=verdict,
        evaluator_actor=who.id,
        evaluator_agent=who.agent[:200],
        evaluator_model=evaluator_model.strip()[:120],
        holdout_run_ids=clean_holdouts,
        overlap_warning=overlap_warning,
        case_results=list(case_results or []),
        summary=summary[:4000],
    )
    db.add(evaluation)
    if proposal.status == "draft" and verdict in ("pass", "warn"):
        proposal.status = "evaluated"
    db.flush()
    audit(
        db,
        who,
        "proposal.evaluated",
        "proposal",
        proposal.id,
        note=f"[{mode}/{verdict}] {summary[:200]}",
        data={"overlap_warning": overlap_warning, "overlapping_runs": sorted(overlap)},
    )
    return {
        "proposal_id": proposal.id,
        "proposal_status": proposal.status,
        "evaluation": evaluation_view(evaluation),
        "overlap_runs": sorted(overlap),
    }


def _require_manager(who: Actor) -> None:
    if who.via != "web" or not who.manages:
        raise Refused("请由管理者在网页上确认此操作", 403)


def _lock_skill(db: Session, name: str) -> None:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:name))"), {"name": name})


def reject_proposal(db: Session, who: Actor, *, proposal_id: str, reason: str) -> dict[str, Any]:
    _require_manager(who)
    proposal = db.get(SkillProposal, proposal_id.strip(), with_for_update=True, populate_existing=True)
    if proposal is None:
        raise Refused(f"找不到提案 {proposal_id}", 404)
    if proposal.status in ("applied", "rejected", "rolled_back"):
        raise Refused(f"提案 {proposal.id} 当前状态为 {proposal.status}，不能驳回", 409)
    reason = reason.strip()
    if not reason:
        raise Refused("驳回提案请写明原因，避免后续重复提出同类建议", 400)
    proposal.status = "rejected"
    proposal.decided_by = who.id
    proposal.decided_at = now()
    proposal.decision_note = reason[:1000]
    audit(db, who, "proposal.rejected", "proposal", proposal.id, note=proposal.decision_note)
    return proposal_view(db, proposal)


def apply_proposal(
    db: Session,
    who: Actor,
    *,
    proposal_id: str,
    decision_note: str,
    expected_base_digest: str | None = None,
    sync_evals_file: bool = False,
) -> dict[str, Any]:
    """Apply an approved skill proposal atomically, snapshotting previous & new versions."""
    _require_manager(who)
    note = decision_note.strip()
    if not note:
        raise Refused("采纳落盘必须填写确认说明（decision_note）", 400)

    name = db.scalar(select(SkillProposal.skill_name).where(SkillProposal.id == proposal_id.strip()))
    if name is None:
        raise Refused(f"找不到提案 {proposal_id}", 404)
    _lock_skill(db, name)
    proposal = db.get(SkillProposal, proposal_id.strip(), with_for_update=True, populate_existing=True)
    if proposal.status in ("applied", "rejected", "rolled_back"):
        raise Refused(f"提案 {proposal.id} 当前状态为 {proposal.status}，无法重复落盘", 409)

    verdict = db.scalar(select(ProposalEvaluation.verdict)
                        .where(ProposalEvaluation.proposal_id == proposal.id)
                        .order_by(ProposalEvaluation.id.desc()).limit(1))
    if verdict not in ("pass", "warn"):
        detail = "尚无评估" if verdict is None else f"最近评估为 {verdict}"
        raise Refused(f"{detail}，请先取得 pass 或 warn 的评估结论", 409)

    guardrail_passed = bool((proposal.guardrail_report or {}).get("passed", False))
    if not guardrail_passed:
        errs = (proposal.guardrail_report or {}).get("errors") or []
        raise Refused(f"提案未通过静态守门检查，禁止落盘：{'；'.join(errs)}", 409)

    folder = library_dir() / name
    if proposal.kind == "create" and (folder.exists() or folder.is_symlink()):
        raise Refused(f"技能目录 {name} 已存在", 409)
    current_bundle = read_skill_bundle(name)
    current_digest = current_bundle.get(ENTRY, {}).get("digest", "")
    changes = dict(proposal.proposed_files)
    if sync_evals_file:
        changes["evals/cases.json"] = _evals_text(db, name)
    deleted = list(proposal.deleted_files)
    validate_change_paths(folder, [*changes, *deleted], current_bundle)
    stale = ENTRY if proposal.kind != "create" and ENTRY not in current_bundle else None
    if proposal.base_files:
        for rel in [*changes, *deleted]:
            if current_bundle.get(rel, {}).get("digest") != proposal.base_files.get(rel):
                stale = rel
                break
    elif current_digest != proposal.base_digest:
        stale = ENTRY
    if expected_base_digest is not None and current_digest != expected_base_digest.strip():
        stale = stale or ENTRY
    if stale:
        raise Refused(f"技能已被其他改动更新（{stale}），请重新生成提案", 409)

    # Capture the pre-change state for rollback.
    if current_bundle:
        _snapshot_bundle(db, who, name, current_bundle, note=f"应用 {proposal.id} 前自动留底")

    final_files = {rel: meta["content"] for rel, meta in current_bundle.items()}
    for rel in proposal.deleted_files or []:
        final_files.pop(rel, None)
    final_files.update(changes)
    if sync_evals_file:
        proposal.proposed_files = changes
        proposal.diff_text, _ = compute_unified_diff(
            {rel: meta["content"] for rel, meta in current_bundle.items()}, final_files
        )

    secret_hits = find_secrets_in_payload(changes)
    if secret_hits:
        raise Refused(f"落盘前二次检测发现疑似密钥（{', '.join(secret_hits)}），已中止", 400)

    written_bundle = bundle_for_files(final_files, current_bundle)
    new_snap = _snapshot_bundle(
        db,
        who,
        name,
        written_bundle,
        proposal_id=proposal.id,
        note=f"{proposal.id}: {note}",
    )

    entry_text = written_bundle[ENTRY]["content"]
    fm = parse_front_matter(entry_text)
    record = _ensure_skill_record(db, name, owner_id=who.id)
    record.current_digest = written_bundle[ENTRY]["digest"]
    record.description = fm.get("description", record.description)
    parsed_tags = list(parse_tags(fm.get("tags", "")))
    if parsed_tags:
        record.tags = parsed_tags
    if record.maturity == "draft" and proposal.kind in ("optimize", "prune"):
        record.maturity = "incubating"

    proposal.status = "applied"
    proposal.decided_by = who.id
    proposal.decided_at = now()
    proposal.decision_note = note[:1000]
    proposal.applied_snapshot_id = new_snap.id

    audit(
        db,
        who,
        "proposal.applied",
        "proposal",
        proposal.id,
        note=note[:500],
        data={
            "skill": name,
            "previous_digest": current_digest,
            "new_digest": new_snap.entry_digest,
            "version_tag": new_snap.version_tag,
            "snapshot_id": new_snap.id,
        },
    )
    result = {
        "proposal": proposal_view(db, proposal),
        "snapshot": snapshot_view(new_snap),
        "current_digest": new_snap.entry_digest,
    }
    db.flush()
    write_skill_bundle(name, changes, deleted_files=deleted, create_only=proposal.kind == "create")
    return result


def list_snapshots(db: Session, skill_name: str) -> list[dict[str, Any]]:
    name = validate_skill_name(skill_name)
    rows = db.scalars(
        select(SkillSnapshot).where(SkillSnapshot.skill_name == name).order_by(desc(SkillSnapshot.id))
    ).all()
    return [snapshot_view(row) for row in rows]


def rollback_skill(
    db: Session,
    who: Actor,
    *,
    skill_name: str,
    reason: str,
    snapshot_id: int | None = None,
    version_tag: str | None = None,
) -> dict[str, Any]:
    """Losslessly restore a skill directory to an earlier snapshot."""
    _require_manager(who)
    reason = reason.strip()
    if not reason:
        raise Refused("请填写回滚原因（reason）", 400)
    name = validate_skill_name(skill_name)

    _lock_skill(db, name)
    snapshots = db.scalars(
        select(SkillSnapshot).where(SkillSnapshot.skill_name == name).order_by(desc(SkillSnapshot.id))
    ).all()
    if not snapshots:
        raise Refused(f"技能 {name} 还没有历史快照，无法回滚", 404)

    current_bundle = read_skill_bundle(name)
    current_digest = current_bundle[ENTRY]["digest"] if ENTRY in current_bundle else ""

    current_version = bundle_digest(current_bundle)
    target: SkillSnapshot | None = None
    if snapshot_id is not None:
        target = next((s for s in snapshots if s.id == snapshot_id), None)
    elif version_tag:
        tag = version_tag.strip()
        target = next((s for s in snapshots if s.version_tag == tag), None)
    else:
        target = next((s for s in snapshots if s.bundle_digest != current_version), None)

    if target is None:
        raise Refused(f"找不到可回滚的目标快照（当前指纹：{current_digest or '空'}）", 404)

    # Preserve current on-disk state if unsaved before rolling back.
    if ENTRY in current_bundle and not any(s.bundle_digest == current_version for s in snapshots):
        _snapshot_bundle(db, who, name, current_bundle, note=f"回滚到 {target.version_tag} 前自动留底")

    restore_files = {rel: str(meta["content"]) for rel, meta in (target.files or {}).items()}
    written = bundle_for_files(restore_files, current_bundle)
    new_snap = _snapshot_bundle(
        db,
        who,
        name,
        written,
        note=f"回滚至 {target.version_tag}（#{target.id}）：{reason}",
    )

    record = _ensure_skill_record(db, name, owner_id=who.id)
    record.current_digest = written[ENTRY]["digest"]
    fm = parse_front_matter(written[ENTRY]["content"])
    if fm.get("description"):
        record.description = fm["description"]

    newer = db.scalars(select(SkillProposal).where(
        SkillProposal.skill_name == name,
        SkillProposal.status == "applied",
        SkillProposal.applied_snapshot_id > target.id,
    ))
    for proposal in newer:
        proposal.status = "rolled_back"

    audit(
        db,
        who,
        "skill.rolled_back",
        "skill",
        name,
        note=reason[:500],
        data={
            "from_digest": current_digest,
            "to_snapshot_id": target.id,
            "to_version_tag": target.version_tag,
            "to_digest": target.entry_digest,
            "new_snapshot_id": new_snap.id,
        },
    )
    result = {
        "skill": name,
        "restored_from": snapshot_view(target),
        "new_snapshot": snapshot_view(new_snap),
        "current_digest": written[ENTRY]["digest"],
    }
    db.flush()
    write_skill_bundle(name, restore_files)
    return result


def promote_skill(
    db: Session,
    who: Actor,
    *,
    skill_name: str,
    target_maturity: str,
    note: str = "",
    min_verified_runs: int = 2,
    force: bool = False,
) -> dict[str, Any]:
    """Validate reusability readiness and advance skill maturity (optionally publishing to team skills dir)."""
    _require_manager(who)
    if force and not who.admin:
        raise Refused("仅管理员可强制晋升技能", 403)
    name = validate_skill_name(skill_name)
    _lock_skill(db, name)
    if target_maturity not in SKILL_MATURITIES:
        raise Refused(f"成熟度必须是：{'、'.join(SKILL_MATURITIES)}", 400)

    bundle = read_skill_bundle(name)
    if ENTRY not in bundle and target_maturity != "archived":
        raise Refused(f"技能 {name} 在磁盘技能库中不存在", 404)

    record = _ensure_skill_record(db, name, owner_id=who.id)
    health = skill_health(db, name, days=0)
    current_digest = bundle[ENTRY]["digest"] if ENTRY in bundle else ""
    current_ver = next((v for v in health["versions"] if v["digest"] == current_digest), None)
    cur_stats = current_ver["stats"] if current_ver else {"verified_golden_count": 0, "avg_user_corrections": None}

    checks: list[dict[str, Any]] = []
    if target_maturity in ("reusable", "published"):
        files_map = {rel: meta["content"] for rel, meta in bundle.items()}
        entry_text = files_map.get(ENTRY, "")
        fm = parse_front_matter(entry_text)
        secret_hits = find_secrets_in_payload(files_map)
        hardcoding = []
        for rel, content in files_map.items():
            if not rel.startswith("evals/"):
                hardcoding.extend(find_hardcoding_warnings(content))

        checks.append({"check": "frontmatter_valid", "ok": bool(fm.get("description")), "detail": "SKILL.md 含有效触发说明"})
        checks.append(
            {
                "check": "within_line_limit",
                "ok": len(entry_text.splitlines()) <= (record.line_limit or DEFAULT_LINE_LIMIT),
                "detail": f"{len(entry_text.splitlines())}/{record.line_limit or DEFAULT_LINE_LIMIT} 行",
            }
        )
        checks.append({"check": "no_secrets", "ok": len(secret_hits) == 0, "detail": "无密钥泄露" if not secret_hits else str(secret_hits)})
        checks.append(
            {
                "check": "de_specialized",
                "ok": len(hardcoding) == 0,
                "detail": "无个人路径/硬编码任务号" if not hardcoding else "；".join(hardcoding[:3]),
            }
        )
        checks.append(
            {
                "check": "verified_golden_runs",
                "ok": cur_stats["verified_golden_count"] >= min_verified_runs,
                "detail": f"当前版本已确认黄金样本 {cur_stats['verified_golden_count']}/{min_verified_runs} 条",
            }
        )
        checks.append(
            {
                "check": "has_eval_cases",
                "ok": health["active_eval_cases"] >= 1,
                "detail": f"配套回归考题 {health['active_eval_cases']} 条",
            }
        )
        failed = [c for c in checks if not c["ok"]]
        if failed and not force:
            reasons = "；".join(f"{c['check']}({c['detail']})" for c in failed)
            raise Refused(f"技能 {name} 尚未满足晋升 {target_maturity} 的可复用条件：{reasons}", 409)

    previous = record.maturity
    record.maturity = target_maturity
    published_path: str | None = None
    if target_maturity == "published":
        record.published_at = now()
        published_path = str(publish_dir() / name) if publish_dir() else None

    audit(
        db,
        who,
        "skill.promoted",
        "skill",
        name,
        note=note.strip()[:500],
        data={
            "from": previous,
            "to": target_maturity,
            "digest": current_digest,
            "force": force,
            "published_path": published_path,
        },
    )
    result = {
        "skill": name,
        "from_maturity": previous,
        "maturity": record.maturity,
        "current_digest": current_digest,
        "readiness_checks": checks,
        "published_path": published_path,
    }
    if target_maturity == "published":
        # Database first, disk last: a failed record leaves the published folder untouched.
        db.flush()
        copy_skill_to_publish(name)
    return result


def export_vault(db: Session) -> dict[str, Any]:
    """Portable Viking-style directory export (memory://...) in Markdown/JSON so data is never locked in."""
    skills = list_skills(db)
    runs = db.scalars(select(WorkflowRun).where(WorkflowRun.status != "deleted").order_by(desc(WorkflowRun.started_at)).limit(200)).all()
    proposals = db.scalars(select(SkillProposal).order_by(desc(SkillProposal.created_at)).limit(100)).all()
    return {
        "exported_at": iso(now()),
        "tree": {
            "memory://skills/": [
                {
                    "uri": s["uri"],
                    "maturity": s["maturity"],
                    "digest": s["current_digest"],
                    "description": s["description"],
                }
                for s in skills
            ],
            "memory://runs/": [
                {
                    "uri": f"memory://runs/{r.workflow_key}/{r.id}",
                    "outcome": r.outcome,
                    "verified": bool(r.verified),
                    "l0_one_liner": r.l0_one_liner,
                }
                for r in runs
            ],
            "memory://proposals/": [
                {
                    "uri": f"memory://proposals/{p.skill_name}/{p.id}",
                    "kind": p.kind,
                    "status": p.status,
                    "title": p.title,
                }
                for p in proposals
            ],
        },
    }


def eval_case_view(case: SkillEvalCase) -> dict[str, Any]:
    return {
        "id": case.id,
        "skill_name": case.skill_name,
        "title": case.title,
        "scenario_prompt": case.scenario_prompt,
        "expected_checks": list(case.expected_checks or []),
        "anti_patterns": list(case.anti_patterns or []),
        "source_run_id": case.source_run_id,
        "verified_by": case.verified_by,
        "active": bool(case.active),
        "created_at": iso(case.created_at),
    }


def evaluation_view(ev: ProposalEvaluation) -> dict[str, Any]:
    return {
        "id": ev.id,
        "proposal_id": ev.proposal_id,
        "mode": ev.mode,
        "verdict": ev.verdict,
        "evaluator_actor": ev.evaluator_actor,
        "evaluator_agent": ev.evaluator_agent,
        "evaluator_model": ev.evaluator_model,
        "holdout_run_ids": list(ev.holdout_run_ids or []),
        "overlap_warning": bool(ev.overlap_warning),
        "case_results": list(ev.case_results or []),
        "summary": ev.summary,
        "created_at": iso(ev.created_at),
    }


def snapshot_view(snap: SkillSnapshot) -> dict[str, Any]:
    return {
        "id": snap.id,
        "skill_name": snap.skill_name,
        "version_tag": snap.version_tag,
        "entry_digest": snap.entry_digest,
        "bundle_digest": snap.bundle_digest,
        "files": sorted((snap.files or {}).keys()),
        "proposal_id": snap.proposal_id,
        "note": snap.note,
        "created_by": snap.created_by,
        "created_at": iso(snap.created_at),
    }


def proposal_view(db: Session, proposal: SkillProposal) -> dict[str, Any]:
    evals = db.scalars(
        select(ProposalEvaluation)
        .where(ProposalEvaluation.proposal_id == proposal.id)
        .order_by(desc(ProposalEvaluation.id))
    ).all()
    return {
        "id": proposal.id,
        "uri": f"memory://proposals/{proposal.skill_name}/{proposal.id}",
        "skill_name": proposal.skill_name,
        "kind": proposal.kind,
        "title": proposal.title,
        "rationale": proposal.rationale,
        "base_digest": proposal.base_digest,
        "proposed_files": sorted((proposal.proposed_files or {}).keys()),
        "deleted_files": list(proposal.deleted_files or []),
        "diff_text": proposal.diff_text,
        "evidence_run_ids": list(proposal.evidence_run_ids or []),
        "change_items": list(proposal.change_items or []),
        "guardrail_report": dict(proposal.guardrail_report or {}),
        "status": proposal.status,
        "created_by": proposal.created_by,
        "created_via": proposal.created_via,
        "created_agent": proposal.created_agent,
        "decided_by": proposal.decided_by,
        "decided_at": iso(proposal.decided_at),
        "decision_note": proposal.decision_note,
        "applied_snapshot_id": proposal.applied_snapshot_id,
        "evaluations": [evaluation_view(ev) for ev in evals],
        "created_at": iso(proposal.created_at),
        "updated_at": iso(proposal.updated_at),
    }
