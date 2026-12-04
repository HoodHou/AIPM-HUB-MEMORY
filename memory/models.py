"""SQLAlchemy 2.0 ORM tables for workflow telemetry, skill snapshots, proposals, evals, and audits."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    Text,
    event,
    false,
    func,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

MEMBER_ROLES = ("admin", "manager", "member")
RUN_STATUSES = ("active", "finished", "deleted")
RUN_OUTCOMES = ("in_progress", "success", "partial", "failed", "abandoned")
EVENT_SOURCES = ("mcp", "hook", "hub", "human")
EVENT_KINDS = (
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
)
SKILL_MATURITIES = ("draft", "incubating", "reusable", "published", "archived")
PROPOSAL_KINDS = ("create", "optimize", "prune")
PROPOSAL_STATUSES = ("draft", "evaluated", "approved", "applied", "rejected", "rolled_back")
EVAL_MODES = ("holdout_review", "replay", "ab_compare")
EVAL_VERDICTS = ("pass", "warn", "fail")


class Base(DeclarativeBase):
    pass


def _moment(**options) -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), **options)


def _later() -> Mapped[datetime | None]:
    return mapped_column(DateTime(timezone=True))


class Member(Base):
    __tablename__ = "members"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, server_default=true())
    recording_paused_at: Mapped[datetime | None] = _later()
    recording_resumed_at: Mapped[datetime | None] = _later()
    recording_paused: Mapped[bool] = mapped_column(Boolean, server_default=false())
    created_at: Mapped[datetime] = _moment()


class MemberToken(Base):
    """Only the SHA-256 digest of a personal token is persisted."""

    __tablename__ = "member_tokens"

    digest: Mapped[str] = mapped_column(Text, primary_key=True)
    member_id: Mapped[str] = mapped_column(ForeignKey("members.id"))
    label: Mapped[str] = mapped_column(Text, server_default="")
    created_at: Mapped[datetime] = _moment()
    revoked_at: Mapped[datetime | None] = _later()


class HookBatch(Base):
    __tablename__ = "hook_batches"

    member_id: Mapped[str] = mapped_column(ForeignKey("members.id"), primary_key=True)
    batch_id: Mapped[str] = mapped_column(Text, primary_key=True)
    created_at: Mapped[datetime] = _moment(index=True)


class RecordingPause(Base):
    __tablename__ = "recording_pauses"

    member_id: Mapped[str] = mapped_column(ForeignKey("members.id"), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), primary_key=True)
    ended_at: Mapped[datetime | None] = _later()


class WorkflowRun(Base):
    """One traced workflow execution, optionally linked to an AIPM-HUB work item."""

    __tablename__ = "workflow_runs"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    actor_id: Mapped[str] = mapped_column(ForeignKey("members.id"))
    started_via: Mapped[str] = mapped_column(Text, server_default="human")
    session_id: Mapped[str] = mapped_column(Text, server_default="")
    workflow_key: Mapped[str] = mapped_column(Text, server_default="daily-workflow")
    title: Mapped[str] = mapped_column(Text)
    goal: Mapped[str] = mapped_column(Text, server_default="")
    status: Mapped[str] = mapped_column(Text, server_default="active")
    outcome: Mapped[str] = mapped_column(Text, server_default="in_progress")
    verified: Mapped[bool] = mapped_column(Boolean, server_default=false())
    verified_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    verified_at: Mapped[datetime | None] = _later()
    verification_note: Mapped[str] = mapped_column(Text, server_default="")

    # Optional AIPM-HUB linkage.
    hub_task_id: Mapped[str | None] = mapped_column(Text)
    hub_pipeline_id: Mapped[str | None] = mapped_column(Text)
    hub_pipeline_step: Mapped[str | None] = mapped_column(Text)
    hub_pipeline_revision: Mapped[int | None] = mapped_column(Integer)

    # Host / environment identity.
    agent: Mapped[str] = mapped_column(Text, server_default="")
    model: Mapped[str] = mapped_column(Text, server_default="")
    machine: Mapped[str] = mapped_column(Text, server_default="")
    repo_name: Mapped[str] = mapped_column(Text, server_default="")

    # Telemetry counters & artifacts.
    started_at: Mapped[datetime] = _moment()
    finished_at: Mapped[datetime | None] = _later()
    duration_sec: Mapped[int | None] = mapped_column(Integer)
    turn_count: Mapped[int] = mapped_column(Integer, server_default="0")
    tool_call_count: Mapped[int] = mapped_column(Integer, server_default="0")
    tool_error_count: Mapped[int] = mapped_column(Integer, server_default="0")
    retry_count: Mapped[int] = mapped_column(Integer, server_default="0")
    user_correction_count: Mapped[int] = mapped_column(Integer, server_default="0")
    friction_count: Mapped[int] = mapped_column(Integer, server_default="0")
    check_pass_count: Mapped[int] = mapped_column(Integer, server_default="0")
    check_fail_count: Mapped[int] = mapped_column(Integer, server_default="0")
    files_changed: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    skills_used: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default="[]")
    tags: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")

    # Structured reflection (L1) and one-line digest (L0).
    summary: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    l0_one_liner: Mapped[str] = mapped_column(Text, server_default="")
    updated_at: Mapped[datetime] = _moment(onupdate=func.now())


class RunEvent(Base):
    """Fine-grained telemetry point belonging to a workflow run."""

    __tablename__ = "run_events"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("workflow_runs.id", ondelete="CASCADE"))
    seq: Mapped[int] = mapped_column(Integer)
    at: Mapped[datetime] = _moment()
    source: Mapped[str] = mapped_column(Text, server_default="mcp")
    kind: Mapped[str] = mapped_column(Text)
    phase: Mapped[str] = mapped_column(Text, server_default="")
    skill_name: Mapped[str | None] = mapped_column(Text)
    skill_file: Mapped[str | None] = mapped_column(Text)
    skill_digest: Mapped[str | None] = mapped_column(Text)
    tool_name: Mapped[str | None] = mapped_column(Text)
    ok: Mapped[bool | None] = mapped_column(Boolean)
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    summary: Mapped[str] = mapped_column(Text, server_default="")
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")


class SkillRecord(Base):
    """Cultivation registry and maturity lifecycle of a skill."""

    __tablename__ = "skills_catalog"

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    title: Mapped[str] = mapped_column(Text, server_default="")
    description: Mapped[str] = mapped_column(Text, server_default="")
    maturity: Mapped[str] = mapped_column(Text, server_default="draft")
    current_digest: Mapped[str] = mapped_column(Text, server_default="")
    target_repo: Mapped[str] = mapped_column(Text, server_default="default")
    owner_id: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    tags: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    line_limit: Mapped[int] = mapped_column(Integer, server_default="500")
    created_at: Mapped[datetime] = _moment()
    updated_at: Mapped[datetime] = _moment(onupdate=func.now())
    published_at: Mapped[datetime | None] = _later()


class SkillSnapshot(Base):
    """Immutable full-folder snapshot of a skill version for comparisons and lossless rollback."""

    __tablename__ = "skill_snapshots"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    skill_name: Mapped[str] = mapped_column(Text)
    version_tag: Mapped[str] = mapped_column(Text)
    bundle_digest: Mapped[str] = mapped_column(Text, server_default="")
    entry_digest: Mapped[str] = mapped_column(Text)
    files: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    proposal_id: Mapped[str | None] = mapped_column(Text)
    note: Mapped[str] = mapped_column(Text, server_default="")
    created_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    created_at: Mapped[datetime] = _moment()


class SkillProposal(Base):
    """Evidence-bound small-step proposal to create, optimize, or prune a skill."""

    __tablename__ = "skill_proposals"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    skill_name: Mapped[str] = mapped_column(Text)
    kind: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    rationale: Mapped[str] = mapped_column(Text, server_default="")
    base_files: Mapped[dict[str, str]] = mapped_column(JSONB, server_default="{}")
    base_digest: Mapped[str] = mapped_column(Text, server_default="")
    proposed_files: Mapped[dict[str, str]] = mapped_column(JSONB, server_default="{}")
    deleted_files: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    diff_text: Mapped[str] = mapped_column(Text, server_default="")
    evidence_run_ids: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    change_items: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default="[]")
    guardrail_report: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")
    status: Mapped[str] = mapped_column(Text, server_default="draft")
    created_by: Mapped[str] = mapped_column(ForeignKey("members.id"))
    created_via: Mapped[str] = mapped_column(Text, server_default="mcp")
    created_agent: Mapped[str] = mapped_column(Text, server_default="")
    decided_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    decided_at: Mapped[datetime | None] = _later()
    decision_note: Mapped[str] = mapped_column(Text, server_default="")
    applied_snapshot_id: Mapped[int | None] = mapped_column(ForeignKey("skill_snapshots.id"))
    created_at: Mapped[datetime] = _moment()
    updated_at: Mapped[datetime] = _moment(onupdate=func.now())


class SkillEvalCase(Base):
    """Reusable anonymized benchmark/regression eval case attached to a skill."""

    __tablename__ = "skill_eval_cases"

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    skill_name: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    scenario_prompt: Mapped[str] = mapped_column(Text)
    expected_checks: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    anti_patterns: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    source_run_id: Mapped[str | None] = mapped_column(Text)
    verified_by: Mapped[str | None] = mapped_column(ForeignKey("members.id"))
    active: Mapped[bool] = mapped_column(Boolean, server_default=true())
    created_at: Mapped[datetime] = _moment()


class ProposalEvaluation(Base):
    """Independent evaluation record (holdout review, replay, or A/B check) for a skill proposal."""

    __tablename__ = "proposal_evaluations"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    proposal_id: Mapped[str] = mapped_column(ForeignKey("skill_proposals.id", ondelete="CASCADE"))
    mode: Mapped[str] = mapped_column(Text)
    verdict: Mapped[str] = mapped_column(Text)
    evaluator_actor: Mapped[str] = mapped_column(ForeignKey("members.id"))
    evaluator_agent: Mapped[str] = mapped_column(Text, server_default="")
    evaluator_model: Mapped[str] = mapped_column(Text, server_default="")
    holdout_run_ids: Mapped[list[str]] = mapped_column(JSONB, server_default="[]")
    overlap_warning: Mapped[bool] = mapped_column(Boolean, server_default=false())
    case_results: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default="[]")
    summary: Mapped[str] = mapped_column(Text, server_default="")
    created_at: Mapped[datetime] = _moment()


class AuditDecision(Base):
    """Immutable audit trail for governance and human decisions."""

    __tablename__ = "audit_decisions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    at: Mapped[datetime] = _moment()
    actor_id: Mapped[str] = mapped_column(ForeignKey("members.id"))
    via: Mapped[str] = mapped_column(Text, server_default="mcp")
    agent: Mapped[str] = mapped_column(Text, server_default="")
    action: Mapped[str] = mapped_column(Text)
    target_type: Mapped[str] = mapped_column(Text)
    target_id: Mapped[str] = mapped_column(Text)
    note: Mapped[str] = mapped_column(Text, server_default="")
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default="{}")


@event.listens_for(SkillEvalCase, "before_insert")
@event.listens_for(ProposalEvaluation, "before_insert")
def _scan_evaluation(mapper, connection, row):
    """Check every stored evaluation field, including nested case results."""
    from memory.auth import Refused
    from memory.sanitize import find_secrets_in_payload

    values = [getattr(row, column.key) for column in mapper.column_attrs]
    if find_secrets_in_payload(values):
        raise Refused("考题或评估中检测到疑似密钥，请先脱敏", 400)
