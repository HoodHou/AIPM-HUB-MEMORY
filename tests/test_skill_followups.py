"""Publishing carries pictures, an old file cannot block later changes, and confirmed cases stay confirmed."""

import unittest
from unittest.mock import patch

from memory import cultivation as c, db
from memory.auth import Actor, Refused
from memory.models import Member, SkillRecord, WorkflowRun
from tests.support import temporary_database

PICTURE = b"\x89PNG\x00\xff"


class SkillFollowupTests(unittest.TestCase):
    def setUp(self):
        env = self.enterContext(temporary_database())
        self.folder = env["skills_dir"] / "demo"
        self.published = env["publish_dir"] / "demo"
        self.folder.mkdir()
        (self.folder / "SKILL.md").write_bytes(b"---\nname: demo\ndescription: example\n---\n")
        (self.folder / "notes.md").write_bytes(b"old")
        self.manager = Actor("manager", "Manager", "manager")
        self.agent = Actor("manager", "Manager", "manager", via="mcp")
        with db.session() as session:
            session.add(Member(id="manager", name="Manager", role="manager"))
            session.flush()
            session.add(WorkflowRun(id="source", title="source", actor_id="manager", status="finished"))

    def promote(self, **kwargs):
        with db.session() as session:
            return c.promote_skill(session, Actor("admin", "Admin", "admin"), skill_name="demo",
                                   target_maturity="published", force=True, **kwargs)

    def add_admin(self):
        with db.session() as session:
            session.add(Member(id="admin", name="Admin", role="admin"))

    def test_publishing_carries_pictures_and_keeps_what_is_only_there(self):
        self.add_admin()
        (self.folder / "assets").mkdir()
        (self.folder / "assets" / "shot.png").write_bytes(PICTURE)
        self.published.mkdir()
        (self.published / "theirs.bin").write_bytes(b"\x00keep")
        (self.published / "stale.md").write_bytes(b"gone from the source")
        self.promote()
        self.assertEqual((self.published / "assets" / "shot.png").read_bytes(), PICTURE)
        self.assertEqual((self.published / "theirs.bin").read_bytes(), b"\x00keep")
        self.assertEqual((self.published / "notes.md").read_bytes(), b"old")
        self.assertFalse((self.published / "stale.md").exists())

    def test_failed_publish_copy_leaves_the_skill_unpublished(self):
        self.add_admin()
        with patch.object(c, "copy_skill_to_publish", side_effect=OSError("disk")), self.assertRaises(OSError):
            self.promote()
        with db.session() as session:
            record = session.get(SkillRecord, "demo")
            self.assertTrue(record is None or record.maturity != "published")
        self.assertFalse(self.published.exists())

    def test_old_file_that_trips_the_scan_does_not_block_other_changes(self):
        (self.folder / "legacy.md").write_bytes(("token sk-" + "a" * 24).encode())
        with db.session() as session:
            pid = c.propose_skill_change(
                session, self.agent, skill_name="demo", kind="optimize", title="Update", rationale="Evidence",
                evidence_run_ids=["source"], proposed_files={"notes.md": "new"},
            )["id"]
            c.evaluate_proposal(session, self.agent, proposal_id=pid, mode="holdout_review", verdict="pass", summary="ok")
        with db.session() as session:
            view = c.apply_proposal(session, self.manager, proposal_id=pid, decision_note="Approve")
        self.assertEqual(view["proposal"]["status"], "applied")
        self.assertEqual((self.folder / "notes.md").read_bytes(), b"new")

    def test_agent_cannot_retire_a_confirmed_case(self):
        def case(session, who, **kwargs):
            return c.manage_eval_cases(session, who, skill_name="demo", **kwargs)

        with db.session() as session:
            added = dict(action="add", title="t", scenario_prompt="p", expected_checks=["x"])
            confirmed = case(session, self.agent, **added)["case"]["id"]
            loose = case(session, self.agent, **added)["case"]["id"]
            case(session, self.manager, action="verify", case_id=confirmed)
        with db.session() as session:
            with self.assertRaises(Refused) as refused:
                case(session, self.agent, action="deactivate", case_id=confirmed)
            self.assertEqual(refused.exception.status, 403)
            self.assertFalse(case(session, self.agent, action="deactivate", case_id=loose)["case"]["active"])
            self.assertFalse(case(session, self.manager, action="deactivate", case_id=confirmed)["case"]["active"])


if __name__ == "__main__":
    unittest.main()
