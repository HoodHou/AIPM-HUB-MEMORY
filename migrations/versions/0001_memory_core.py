"""Initial AIPM-MEMORY schema: members, runs, events, skills, snapshots, proposals, evals, audits."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE SEQUENCE workflow_run_seq START 1")
    op.execute("CREATE SEQUENCE skill_proposal_seq START 1")
    op.execute("CREATE SEQUENCE skill_eval_case_seq START 1")

    op.create_table(
        "members",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("name", sa.Text, nullable=False),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("recording_paused", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_table(
        "member_tokens",
        sa.Column("digest", sa.Text, primary_key=True),
        sa.Column("member_id", sa.Text, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("label", sa.Text, nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_member_tokens_member", "member_tokens", ["member_id"])

    op.create_table(
        "workflow_runs",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("actor_id", sa.Text, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("session_id", sa.Text, nullable=False, server_default=""),
        sa.Column("workflow_key", sa.Text, nullable=False, server_default="daily-workflow"),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("goal", sa.Text, nullable=False, server_default=""),
        sa.Column("status", sa.Text, nullable=False, server_default="active"),
        sa.Column("outcome", sa.Text, nullable=False, server_default="in_progress"),
        sa.Column("verified", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("verified_by", sa.Text, sa.ForeignKey("members.id")),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column("verification_note", sa.Text, nullable=False, server_default=""),
        sa.Column("hub_task_id", sa.Text),
        sa.Column("hub_pipeline_id", sa.Text),
        sa.Column("hub_pipeline_step", sa.Text),
        sa.Column("hub_pipeline_revision", sa.Integer),
        sa.Column("agent", sa.Text, nullable=False, server_default=""),
        sa.Column("model", sa.Text, nullable=False, server_default=""),
        sa.Column("machine", sa.Text, nullable=False, server_default=""),
        sa.Column("repo_name", sa.Text, nullable=False, server_default=""),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("duration_sec", sa.Integer),
        sa.Column("turn_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("tool_call_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("tool_error_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("retry_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("user_correction_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("friction_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("check_pass_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("check_fail_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("files_changed", JSONB, nullable=False, server_default="[]"),
        sa.Column("skills_used", JSONB, nullable=False, server_default="[]"),
        sa.Column("tags", JSONB, nullable=False, server_default="[]"),
        sa.Column("summary", JSONB, nullable=False, server_default="{}"),
        sa.Column("l0_one_liner", sa.Text, nullable=False, server_default=""),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_workflow_runs_actor_started", "workflow_runs", ["actor_id", "started_at"])
    op.create_index("ix_workflow_runs_workflow_key", "workflow_runs", ["workflow_key"])
    op.create_index("ix_workflow_runs_session", "workflow_runs", ["session_id"])
    op.create_index("ix_workflow_runs_hub_task", "workflow_runs", ["hub_task_id"])

    op.create_table(
        "run_events",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("run_id", sa.Text, sa.ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("seq", sa.Integer, nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("source", sa.Text, nullable=False, server_default="mcp"),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("phase", sa.Text, nullable=False, server_default=""),
        sa.Column("skill_name", sa.Text),
        sa.Column("skill_file", sa.Text),
        sa.Column("skill_digest", sa.Text),
        sa.Column("tool_name", sa.Text),
        sa.Column("ok", sa.Boolean),
        sa.Column("duration_ms", sa.Integer),
        sa.Column("summary", sa.Text, nullable=False, server_default=""),
        sa.Column("data", JSONB, nullable=False, server_default="{}"),
    )
    op.create_index("ix_run_events_run_seq", "run_events", ["run_id", "seq"])
    op.create_index("ix_run_events_skill", "run_events", ["skill_name", "skill_digest"])

    op.create_table(
        "skills_catalog",
        sa.Column("name", sa.Text, primary_key=True),
        sa.Column("title", sa.Text, nullable=False, server_default=""),
        sa.Column("description", sa.Text, nullable=False, server_default=""),
        sa.Column("maturity", sa.Text, nullable=False, server_default="draft"),
        sa.Column("current_digest", sa.Text, nullable=False, server_default=""),
        sa.Column("target_repo", sa.Text, nullable=False, server_default="default"),
        sa.Column("owner_id", sa.Text, sa.ForeignKey("members.id")),
        sa.Column("tags", JSONB, nullable=False, server_default="[]"),
        sa.Column("line_limit", sa.Integer, nullable=False, server_default="500"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("published_at", sa.DateTime(timezone=True)),
    )

    op.create_table(
        "skill_snapshots",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("skill_name", sa.Text, nullable=False),
        sa.Column("version_tag", sa.Text, nullable=False),
        sa.Column("entry_digest", sa.Text, nullable=False),
        sa.Column("files", JSONB, nullable=False, server_default="{}"),
        sa.Column("proposal_id", sa.Text),
        sa.Column("note", sa.Text, nullable=False, server_default=""),
        sa.Column("created_by", sa.Text, sa.ForeignKey("members.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_skill_snapshots_skill_created", "skill_snapshots", ["skill_name", "created_at"])
    op.create_index("ix_skill_snapshots_digest", "skill_snapshots", ["skill_name", "entry_digest"])

    op.create_table(
        "skill_proposals",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("skill_name", sa.Text, nullable=False),
        sa.Column("kind", sa.Text, nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("rationale", sa.Text, nullable=False, server_default=""),
        sa.Column("base_digest", sa.Text, nullable=False, server_default=""),
        sa.Column("proposed_files", JSONB, nullable=False, server_default="{}"),
        sa.Column("deleted_files", JSONB, nullable=False, server_default="[]"),
        sa.Column("diff_text", sa.Text, nullable=False, server_default=""),
        sa.Column("evidence_run_ids", JSONB, nullable=False, server_default="[]"),
        sa.Column("change_items", JSONB, nullable=False, server_default="[]"),
        sa.Column("guardrail_report", JSONB, nullable=False, server_default="{}"),
        sa.Column("status", sa.Text, nullable=False, server_default="draft"),
        sa.Column("created_by", sa.Text, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("created_via", sa.Text, nullable=False, server_default="mcp"),
        sa.Column("created_agent", sa.Text, nullable=False, server_default=""),
        sa.Column("decided_by", sa.Text, sa.ForeignKey("members.id")),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("decision_note", sa.Text, nullable=False, server_default=""),
        sa.Column("applied_snapshot_id", sa.BigInteger, sa.ForeignKey("skill_snapshots.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_skill_proposals_skill_status", "skill_proposals", ["skill_name", "status"])

    op.create_table(
        "skill_eval_cases",
        sa.Column("id", sa.Text, primary_key=True),
        sa.Column("skill_name", sa.Text, nullable=False),
        sa.Column("title", sa.Text, nullable=False),
        sa.Column("scenario_prompt", sa.Text, nullable=False),
        sa.Column("expected_checks", JSONB, nullable=False, server_default="[]"),
        sa.Column("anti_patterns", JSONB, nullable=False, server_default="[]"),
        sa.Column("source_run_id", sa.Text),
        sa.Column("verified_by", sa.Text, sa.ForeignKey("members.id")),
        sa.Column("active", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_skill_eval_cases_skill", "skill_eval_cases", ["skill_name"])

    op.create_table(
        "proposal_evaluations",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("proposal_id", sa.Text, sa.ForeignKey("skill_proposals.id", ondelete="CASCADE"), nullable=False),
        sa.Column("mode", sa.Text, nullable=False),
        sa.Column("verdict", sa.Text, nullable=False),
        sa.Column("evaluator_actor", sa.Text, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("evaluator_agent", sa.Text, nullable=False, server_default=""),
        sa.Column("evaluator_model", sa.Text, nullable=False, server_default=""),
        sa.Column("holdout_run_ids", JSONB, nullable=False, server_default="[]"),
        sa.Column("overlap_warning", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("case_results", JSONB, nullable=False, server_default="[]"),
        sa.Column("summary", sa.Text, nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_proposal_evaluations_proposal", "proposal_evaluations", ["proposal_id"])

    op.create_table(
        "audit_decisions",
        sa.Column("id", sa.BigInteger, sa.Identity(), primary_key=True),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("actor_id", sa.Text, sa.ForeignKey("members.id"), nullable=False),
        sa.Column("via", sa.Text, nullable=False, server_default="mcp"),
        sa.Column("agent", sa.Text, nullable=False, server_default=""),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("target_type", sa.Text, nullable=False),
        sa.Column("target_id", sa.Text, nullable=False),
        sa.Column("note", sa.Text, nullable=False, server_default=""),
        sa.Column("data", JSONB, nullable=False, server_default="{}"),
    )
    op.create_index("ix_audit_decisions_target", "audit_decisions", ["target_type", "target_id"])


def downgrade():
    op.drop_table("audit_decisions")
    op.drop_table("proposal_evaluations")
    op.drop_table("skill_eval_cases")
    op.drop_table("skill_proposals")
    op.drop_table("skill_snapshots")
    op.drop_table("skills_catalog")
    op.drop_table("run_events")
    op.drop_table("workflow_runs")
    op.drop_table("member_tokens")
    op.drop_table("members")
    op.execute("DROP SEQUENCE IF EXISTS skill_eval_case_seq")
    op.execute("DROP SEQUENCE IF EXISTS skill_proposal_seq")
    op.execute("DROP SEQUENCE IF EXISTS workflow_run_seq")
