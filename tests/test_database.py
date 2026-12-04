import unittest

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text

from memory import db
from memory.local import ROOT
from memory.skills_repo import version_of_text
from tests.support import temporary_database


class DatabaseMigrationTests(unittest.TestCase):
    def test_upgrade_downgrade_and_readiness(self):
        with temporary_database():
            self.assertTrue(db.database_ready())
            tables = set(inspect(db.database_engine()).get_table_names())
            expected = {
                "members",
                "member_tokens",
                "hook_batches",
                "recording_pauses",
                "workflow_runs",
                "run_events",
                "skills_catalog",
                "skill_snapshots",
                "skill_proposals",
                "skill_eval_cases",
                "proposal_evaluations",
                "audit_decisions",
            }
            self.assertTrue(expected.issubset(tables))

            cfg = Config(str(ROOT / "alembic.ini"))
            columns = {"skill_proposals": "base_files", "skill_snapshots": "bundle_digest",
                       "members": "recording_paused_at", "workflow_runs": "started_via"}
            for table, column in columns.items():
                self.assertIn(column, {c["name"] for c in inspect(db.database_engine()).get_columns(table)})
            command.downgrade(cfg, "0001")
            for table, column in columns.items():
                self.assertNotIn(column, {c["name"] for c in inspect(db.database_engine()).get_columns(table)})
            command.downgrade(cfg, "base")
            self.assertFalse(db.database_ready())
            command.upgrade(cfg, "head")
            self.assertTrue(db.database_ready())

    def test_upgrade_backfills_existing_snapshot_digest(self):
        with temporary_database(revision="0001"):
            with db.database_engine().begin() as conn:
                conn.execute(text("""
                    INSERT INTO skill_snapshots (skill_name, version_tag, entry_digest, files)
                    VALUES ('demo', 'v1', 'entry', CAST(:files AS jsonb))
                """), {"files": '{"z":{"digest":"ref"},"SKILL.md":{"digest":"entry"}}'})
            command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
            with db.database_engine().connect() as conn:
                digest = conn.scalar(text("SELECT bundle_digest FROM skill_snapshots"))
            self.assertEqual(digest, version_of_text("SKILL.md:entry\nz:ref"))

    def test_0003_preserves_previous_pause_intervals_run_origins_and_tombstones(self):
        with temporary_database(revision="0002"):
            engine = db.database_engine()
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO members (id,name,role) VALUES ('m','m','member')"))
                conn.execute(text("""
                    INSERT INTO audit_decisions (actor_id,action,target_type,target_id,at,data) VALUES
                    ('m','member.recording_toggled','member','m',now()-interval '2 hours',jsonb_build_object('recording_paused', true)),
                    ('m','member.recording_toggled','member','m',now()-interval '1 hour',jsonb_build_object('recording_paused', false))
                """))
                conn.execute(text("""
                    INSERT INTO workflow_runs (id,actor_id,title,status,session_id) VALUES
                    ('old','m','sensitive','deleted','sid'), ('hook','m','active','active','other')
                """))
                conn.execute(text("""
                    INSERT INTO run_events (run_id,seq,source,kind) VALUES ('hook',1,'hook','note')
                """))
            command.upgrade(Config(str(ROOT / "alembic.ini")), "head")
            with engine.connect() as conn:
                start, end = conn.execute(text("SELECT started_at,ended_at FROM recording_pauses")).one()
                self.assertLess(start, end)
                self.assertEqual((start, end), tuple(conn.execute(text(
                    "SELECT recording_paused_at,recording_resumed_at FROM members")).one()))
                self.assertEqual(conn.scalar(text("SELECT started_via FROM workflow_runs WHERE id='hook'")), "hook")
                self.assertEqual(tuple(conn.execute(text(
                    "SELECT title,session_id FROM workflow_runs WHERE id='old'")).one()), ("（已删除）", "sid"))
