"""Regression tests for proposal input boundaries and the preserving writer."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from memory import cultivation as c, skills_repo as repo
from memory.auth import Actor, Refused


class SkillFileTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.library = root / "library"
        self.publish = root / "publish"
        self.enterContext(patch.dict(os.environ, AIPM_MEMORY_SKILLS_DIR=str(self.library),
                                    AIPM_MEMORY_PUBLISH_DIR=str(self.publish)))
        self.folder = self.library / "demo"
        self.folder.mkdir(parents=True)
        self.entry = self.folder / "SKILL.md"
        self.entry.write_bytes(b"old\r\nkeep\r\n")
        self.db = Mock()
        self.actor = Actor("member", "Member", "member")

    def draft(self, **kwargs):
        args = dict(skill_name="demo", kind="optimize", proposed_files={"SKILL.md": "new"},
                    title="title", rationale="reason", evidence_run_ids=[])
        return c.propose_skill_change(self.db, self.actor, **(args | kwargs))

    def refused(self, status, fn, *args, **kwargs):
        with self.assertRaises(Refused) as error:
            fn(*args, **kwargs)
        self.assertEqual(error.exception.status, status)
        self.db.add.assert_not_called()

    def test_only_web_managers_can_decide(self):
        for who in (self.actor, Actor("mgr", "Manager", "manager", via="mcp")):
            for fn, kwargs in (
                (c.apply_proposal, {"proposal_id": "p", "decision_note": "ok"}),
                (c.reject_proposal, {"proposal_id": "p", "reason": "no"}),
                (c.rollback_skill, {"skill_name": "demo", "reason": "undo"}),
                (c.promote_skill, {"skill_name": "demo", "target_maturity": "published"}),
            ):
                with self.subTest(fn=fn.__name__, via=who.via):
                    self.refused(403, fn, self.db, who, **kwargs)

    def test_force_requires_admin(self):
        self.refused(403, c.promote_skill, self.db, Actor("mgr", "Manager", "manager"),
                     skill_name="demo", target_maturity="published", force=True)

    def test_create_refuses_existing_empty_directory(self):
        self.entry.unlink()
        self.refused(409, self.draft, kind="create")

    def test_windows_path_validation(self):
        for path in ("skill.md", "references/nul.md", "a./b.md", "docs/aux", "a/cOm9.txt",
                     "file.md ", "a /b.md", "LPT1", "PRN.txt", "con"):
            with self.subTest(path=path):
                self.refused(400, self.draft, proposed_files={path: "x"})

    def test_case_aliases_against_disk_and_within_change(self):
        (self.folder / "Ref.md").write_bytes(b"x")
        self.refused(400, self.draft, proposed_files={"ref.md": "x"})
        self.refused(400, self.draft, proposed_files={"Notes.md": "x"}, deleted_files=["notes.md"])
        self.refused(400, self.draft, proposed_files={"a/b": "x", "a\\b": "x"})

    def test_refuses_unmanaged_overwrite_and_deletion(self):
        for rel, content in {"binary": b"\0test", "invalid": b"\xff", "large": b"x" * (repo.MAX_FILE + 1),
                             ".private": b"text"}.items():
            (self.folder / rel).write_bytes(content)
            with self.subTest(rel=rel):
                self.refused(400, self.draft, proposed_files={rel: "text"})
                self.refused(400, self.draft, deleted_files=[rel])

    def test_proposal_limits(self):
        for files in ({"x": "x" * (repo.MAX_FILE + 1)}, {"a": "x"*repo.MAX_FILE, "b": "x"*repo.MAX_FILE, "c": "x"},
                      {str(n): "x" for n in range(21)}):
            self.refused(413, self.draft, proposed_files=files)

    def test_secret_content_and_metadata_refused_before_storage(self):
        secret = "sk-" + "a" * 24
        for kwargs in ({"proposed_files": {"notes.md": secret}}, {"rationale": secret}, {"title": secret},
                       {"change_items": [{"nested": [secret]}]}):
            self.refused(400, self.draft, **kwargs)

    def test_preserving_write_and_publish(self):
        dest = self.publish / "demo"
        dest.mkdir(parents=True)
        for folder in [self.folder, dest]:
            (folder / ".settings").write_bytes(b"local")
            (folder / "image.bin").write_bytes(b"\x00\xff")
            (folder / "large").write_bytes(b"x" * (repo.MAX_FILE + 1))
        repo.write_skill_bundle("demo", {"SKILL.md": "new"})
        repo.copy_skill_to_publish("demo")
        for folder in [self.folder, dest]:
            self.assertEqual((folder / "SKILL.md").read_bytes(), b"new")
            self.assertEqual((folder / ".settings").read_bytes(), b"local")
            self.assertEqual((folder / "image.bin").read_bytes(), b"\x00\xff")
            self.assertEqual((folder / "large").read_bytes(), b"x" * (repo.MAX_FILE + 1))

    def test_same_directory_publish_skips_writer(self):
        with patch.dict(os.environ, AIPM_MEMORY_PUBLISH_DIR=str(self.library)), patch.object(repo, "write_skill_bundle") as writer:
            self.assertEqual(repo.copy_skill_to_publish("demo"), str(self.folder.resolve()))
            writer.assert_not_called()

    def test_line_endings_and_one_line_diff(self):
        original = repo.read_skill_bundle("demo")["SKILL.md"]["content"]
        new = "new\nkeep\n"
        diff, stats = repo.compute_unified_diff({"SKILL.md": original}, {"SKILL.md": new})
        self.assertEqual((stats["added_lines"], stats["removed_lines"]), (1, 1))
        self.assertNotIn("\r", diff)
        repo.write_skill_bundle("demo", {"SKILL.md": new, "notes": "a\r\nb"})
        self.assertEqual(self.entry.read_bytes(), b"new\r\nkeep\r\n")
        self.assertEqual((self.folder / "notes").read_bytes(), b"a\nb")

    def test_failed_install_retries_and_restores_backup(self):
        rename = Path.rename
        attempts = []

        def fail_install(src, dst):
            if src.parent.name.startswith(".stage-"):
                attempts.append(src)
                raise PermissionError("busy")
            return rename(src, dst)

        with patch.object(Path, "rename", fail_install), self.assertRaises(PermissionError):
            repo.write_skill_bundle("demo", {"SKILL.md": "new"})
        self.assertGreater(len(attempts), 1)
        self.assertEqual(self.entry.read_bytes(), b"old\r\nkeep\r\n")
