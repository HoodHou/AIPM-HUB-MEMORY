"""Track recording intervals, hook receipts and channel ownership."""

from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade():
    for name in ("recording_paused_at", "recording_resumed_at"):
        op.add_column("members", sa.Column(name, sa.DateTime(timezone=True)))
    op.create_table("recording_pauses",
        sa.Column("member_id", sa.Text, sa.ForeignKey("members.id"), primary_key=True),
        sa.Column("started_at", sa.DateTime(timezone=True), primary_key=True),
        sa.Column("ended_at", sa.DateTime(timezone=True)),
    )
    op.execute("""
        WITH switches AS (
            SELECT actor_id, at, id, (data->>'recording_paused')::boolean AS paused
            FROM audit_decisions WHERE action = 'member.recording_toggled'
        ), changes AS (
            SELECT *, lag(paused) OVER (PARTITION BY actor_id ORDER BY at, id) AS previous FROM switches
        ), intervals AS (
            SELECT *, lead(at) OVER (PARTITION BY actor_id ORDER BY at, id) AS ending
            FROM changes WHERE previous IS DISTINCT FROM paused
        )
        INSERT INTO recording_pauses SELECT actor_id, at, ending FROM intervals WHERE paused
        ON CONFLICT DO NOTHING
    """)
    op.execute("""UPDATE members m SET recording_paused_at =
        (SELECT max(started_at) FROM recording_pauses WHERE member_id=m.id),
        recording_resumed_at=(SELECT max(ended_at) FROM recording_pauses WHERE member_id=m.id)""")
    op.create_table("hook_batches",
        sa.Column("member_id", sa.Text, sa.ForeignKey("members.id"), primary_key=True),
        sa.Column("batch_id", sa.Text, primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_hook_batches_created_at", "hook_batches", ["created_at"])
    op.add_column("workflow_runs", sa.Column("started_via", sa.Text, nullable=False, server_default="human"))
    op.execute("""UPDATE workflow_runs r SET started_via=COALESCE(
        (SELECT source FROM run_events WHERE run_id=r.id ORDER BY seq,id LIMIT 1),'human')""")
    op.execute("""UPDATE workflow_runs SET title='（已删除）', goal='', tags='[]', skills_used='[]',
        files_changed='[]', machine='', repo_name='', summary='{}', l0_one_liner='', verification_note=''
        WHERE status='deleted'""")


def downgrade():
    op.drop_column("workflow_runs", "started_via")
    op.drop_table("hook_batches")
    op.drop_table("recording_pauses")
    op.drop_column("members", "recording_resumed_at")
    op.drop_column("members", "recording_paused_at")
