"""Track proposal file bases and whole-snapshot fingerprints."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("skill_proposals", sa.Column("base_files", JSONB, nullable=False, server_default="{}"))
    op.add_column("skill_snapshots", sa.Column("bundle_digest", sa.Text, nullable=False, server_default=""))
    op.execute("""
        UPDATE skill_snapshots AS s SET bundle_digest = left(encode(sha256(convert_to(
            COALESCE((SELECT string_agg(key || ':' || (value->>'digest'), chr(10) ORDER BY key COLLATE "C")
                      FROM jsonb_each(s.files)), ''), 'UTF8')), 'hex'), 12)
    """)


def downgrade():
    op.drop_column("skill_snapshots", "bundle_digest")
    op.drop_column("skill_proposals", "base_files")
