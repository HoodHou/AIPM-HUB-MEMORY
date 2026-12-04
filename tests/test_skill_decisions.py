"""Skill decisions with real PostgreSQL transactions and isolated folders."""

import unittest
from unittest.mock import patch

from sqlalchemy import event, select, text

from memory import cultivation as c, db
from memory.auth import Actor, Refused
from memory.models import AuditDecision, Member, SkillProposal, SkillSnapshot, WorkflowRun
from memory.skills_repo import read_skill_bundle, version_of_text
from tests.support import temporary_database


class SkillDecisionTests(unittest.TestCase):
    def setUp(self):
        env = self.enterContext(temporary_database())
        self.folder = env["skills_dir"] / "demo"
        self.folder.mkdir()
        self.entry = self.folder / "SKILL.md"
        self.entry.write_bytes(b"---\nname: demo\ndescription: example\n---\n")
        self.ref = self.folder / "references" / "guide.md"
        self.ref.parent.mkdir()
        self.ref.write_bytes(b"old")
        self.manager = Actor("manager", "Manager", "manager")
        self.agent = Actor("manager", "Manager", "manager", via="mcp")
        with db.session() as session:
            session.add(Member(id="manager", name="Manager", role="manager"))
            session.flush()
            session.add_all([WorkflowRun(id=key, title=key, actor_id="manager", status=status)
                             for key, status in (("source", "finished"), ("open", "active"))])

    def draft(self, files=None, **kwargs):
        with db.session() as session:
            return c.propose_skill_change(
                session, self.agent, skill_name="demo", kind="optimize", title="Update",
                rationale="Evidence", evidence_run_ids=["source"],
                proposed_files={"references/guide.md": "new"} if files is None else files, **kwargs,
            )["id"]

    def evaluate(self, pid, verdict="pass", **kwargs):
        with db.session() as session:
            return c.evaluate_proposal(session, self.agent, proposal_id=pid, mode="holdout_review",
                                       verdict=verdict, summary="Review", **kwargs)

    def apply(self, pid, **kwargs):
        with db.session() as session:
            return c.apply_proposal(session, self.manager, proposal_id=pid, decision_note="Approve", **kwargs)

    def ready(self, files=None):
        pid = self.draft(files)
        self.evaluate(pid)
        return pid

    def rollback(self, **kwargs):
        with db.session() as session:
            return c.rollback_skill(session, self.manager, skill_name="demo", reason="Restore", **kwargs)

    def refused(self, status, fn, *args, **kwargs):
        with self.assertRaises(Refused) as exc:
            fn(*args, **kwargs)
        self.assertEqual(exc.exception.status, status)
        return str(exc.exception)

    def test_apply_requires_evaluation(self):
        self.refused(409, self.apply, self.draft())

    def test_latest_fail_overrides_pass(self):
        pid = self.ready()
        self.evaluate(pid, "fail")
        self.assertIn("fail", self.refused(409, self.apply, pid))

    def test_holdout_cannot_overlap(self):
        self.refused(400, self.evaluate, self.draft(), holdout_run_ids=["source"])

    def test_holdouts_must_exist_and_be_finished(self):
        pid = self.draft()
        for rid in ("missing", "open", ""):
            with self.subTest(rid=rid):
                self.refused(400, self.evaluate, pid, holdout_run_ids=[rid])

    def test_manager_can_reject(self):
        pid = self.draft()
        with db.session() as session:
            view = c.reject_proposal(session, self.manager, proposal_id=pid, reason="Reject")
            self.assertEqual(view["status"], "rejected")

    def test_stale_reference_refused_even_with_current_entry_digest(self):
        pid = self.ready()
        self.ref.write_bytes(b"external")
        msg = self.refused(409, self.apply, pid, expected_base_digest=version_of_text(self.entry.read_text()))
        self.assertIn("references/guide.md", msg)
        self.assertEqual(self.ref.read_bytes(), b"external")

    def test_expected_digest_cannot_replace_stale_entry_base(self):
        pid = self.ready({"SKILL.md": self.entry.read_text() + "proposal"})
        self.entry.write_bytes(b"external")
        self.assertIn("SKILL.md", self.refused(409, self.apply, pid, expected_base_digest=version_of_text("external")))

    def test_expected_digest_is_additional_check(self):
        self.refused(409, self.apply, self.ready(), expected_base_digest="wrong")

    def test_legacy_proposal_checks_entry_digest(self):
        pid = self.ready()
        with db.session() as session:
            session.get(SkillProposal, pid).base_files = {}
        self.entry.write_bytes(b"external")
        self.refused(409, self.apply, pid, expected_base_digest=version_of_text("external"))

    def test_create_refuses_directory_that_appeared_after_draft(self):
        with db.session() as session:
            pid = c.propose_skill_change(
                session, self.agent, skill_name="fresh", kind="create", title="Create", rationale="Evidence",
                proposed_files={"SKILL.md": "---\nname: fresh\ndescription: demo\n---\n"},
                evidence_run_ids=["source"],
            )["id"]
        self.evaluate(pid)
        target = self.folder.parent / "fresh"
        target.mkdir()
        self.refused(409, self.apply, pid)
        self.assertEqual(list(target.iterdir()), [])

    def test_stale_deletion_is_refused(self):
        pid = self.draft(files={}, deleted_files=["references/guide.md"])
        self.evaluate(pid)
        self.ref.write_bytes(b"external")
        self.assertIn("references/guide.md", self.refused(409, self.apply, pid))
        self.assertEqual(self.ref.read_bytes(), b"external")

    def test_apply_rechecks_unmanaged_target(self):
        pid = self.ready()
        self.ref.write_bytes(b"\xff")
        self.refused(400, self.apply, pid)
        self.assertEqual(self.ref.read_bytes(), b"\xff")

    def test_unrelated_edit_survives(self):
        pid = self.ready()
        self.entry.write_bytes(self.entry.read_bytes() + b"unrelated")
        self.apply(pid)
        self.assertTrue(self.entry.read_bytes().endswith(b"unrelated"))

    def test_rollback_restores_reference_only_version_and_keeps_unmanaged(self):
        (self.folder / "asset").write_bytes(b"\x00\xff")
        (self.folder / ".private").write_bytes(b"private")
        self.apply(self.ready({"references/guide.md": "new", "extra": "remove me"}))
        self.assertFalse((self.folder / "evals/cases.json").exists())
        self.rollback()
        self.assertEqual(self.ref.read_bytes(), b"old")
        self.assertFalse((self.folder / "extra").exists())
        self.assertEqual((self.folder / "asset").read_bytes(), b"\x00\xff")
        self.assertEqual((self.folder / ".private").read_bytes(), b"private")

    def test_rollback_saves_external_changes_and_marks_all_newer_proposals(self):
        first = self.ready()
        self.apply(first)
        second = self.ready({"references/guide.md": "newer"})
        self.apply(second)
        with db.session() as session:
            target = session.scalar(select(SkillSnapshot.id).order_by(SkillSnapshot.id).limit(1))
        self.ref.write_bytes(b"external")
        self.rollback(snapshot_id=target)
        with db.session() as session:
            self.assertEqual([session.get(SkillProposal, pid).status for pid in (first, second)], ["rolled_back"] * 2)
            snaps = session.scalars(select(SkillSnapshot)).all()
            self.assertEqual(sum(s.files["references/guide.md"]["content"] == "external" for s in snaps), 1)

    def test_admin_force_is_audited_and_manager_can_promote(self):
        with db.session() as session:
            c.promote_skill(session, self.manager, skill_name="demo", target_maturity="incubating")
            admin = Actor("admin", "Admin", "admin")
            session.add(Member(id=admin.id, name=admin.name, role=admin.role))
            session.flush()
            c.promote_skill(session, admin, skill_name="demo", target_maturity="published", force=True)
            rows = session.scalars(select(AuditDecision).where(AuditDecision.action == "skill.promoted")
                                   .order_by(AuditDecision.id)).all()
            self.assertEqual([row.data["force"] for row in rows], [False, True])

    def test_flush_failure_preserves_disk_on_apply_and_rollback(self):
        pid = self.ready()

        def reject_audit(session, *_):
            if any(isinstance(row, AuditDecision) for row in session.new):
                raise RuntimeError("audit failure")

        for rollback in (False, True):
            with self.subTest(rollback=rollback):
                before = read_skill_bundle("demo")
                with self.assertRaisesRegex(RuntimeError, "audit failure"), db.session() as session:
                    event.listen(session, "before_flush", reject_audit)
                    if rollback:
                        c.rollback_skill(session, self.manager, skill_name="demo", reason="Restore")
                    else:
                        c.apply_proposal(session, self.manager, proposal_id=pid, decision_note="Approve")
                self.assertEqual(read_skill_bundle("demo"), before)
                if not rollback:
                    self.apply(pid)

    def test_disk_failure_rolls_back_decision(self):
        pid = self.ready()
        with patch.object(c, "write_skill_bundle", side_effect=OSError("busy")), self.assertRaises(OSError):
            self.apply(pid)
        with db.session() as session:
            self.assertEqual(session.get(SkillProposal, pid).status, "evaluated")
            self.assertIsNone(session.scalar(select(SkillSnapshot.id)))

    def test_decisions_hold_same_skill_lock_until_transaction_ends(self):
        pid = self.ready()
        for decision in ("apply", "rollback", "promote"):
            with self.subTest(decision=decision), db.session() as session:
                if decision == "apply":
                    c.apply_proposal(session, self.manager, proposal_id=pid, decision_note="Approve")
                elif decision == "rollback":
                    c.rollback_skill(session, self.manager, skill_name="demo", reason="Restore")
                else:
                    c.promote_skill(session, self.manager, skill_name="demo", target_maturity="incubating")
                with db.session() as observer:
                    self.assertFalse(observer.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext('demo'))")))
