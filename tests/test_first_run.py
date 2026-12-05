"""First-run and source-selection contracts; synthetic directories only."""
import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ach.cli import main
from ach.reviewed_library import ReviewedLibrary


class FirstRunTests(unittest.TestCase):
    def doctor(self, root):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            status = main(["--root", str(root), "doctor"])
        return status, json.loads(output.getvalue())

    def test_empty_existing_root_is_ready_without_writes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            status, result = self.doctor(root)
            self.assertEqual(status, 0)
            self.assertTrue(result["ok"])
            self.assertEqual(result["checks"]["library"], "empty")
            self.assertEqual(result["checks"]["config"], "optional_absent")
            self.assertEqual(list(root.iterdir()), [])

    def test_missing_root_reports_setup_without_creating_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "missing"
            status, result = self.doctor(root)
            self.assertEqual(status, 1)
            self.assertEqual(result["checks"]["root"], "missing")
            self.assertTrue(result["next_steps"])
            self.assertFalse(root.exists())

    def test_library_file_is_not_an_empty_library(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "library").write_text("keep this file")
            status, result = self.doctor(root)
            self.assertEqual(status, 1)
            self.assertEqual(result["checks"]["library"], "not_directory")
            self.assertEqual((root / "library").read_text(), "keep this file")

    def test_config_directory_is_not_a_config_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "config/ach.toml").mkdir(parents=True)
            status, result = self.doctor(root)
            self.assertEqual(status, 1)
            self.assertEqual(result["checks"]["config"], "not_file")

    def test_missing_fts5_is_not_ready(self):
        with tempfile.TemporaryDirectory() as temporary:
            with patch("ach.cli.sqlite3.connect", side_effect=sqlite3.OperationalError("synthetic FTS failure")):
                status, result = self.doctor(Path(temporary))
            self.assertEqual(status, 1)
            self.assertEqual(result["checks"]["fts5"], "missing")

    def test_doctor_symlink_loops_fail_without_writes_or_tracebacks(self):
        for member in ("root", "library", "config/ach.toml"):
            with self.subTest(member=member), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                root = base / "data"
                root.mkdir()
                target = root if member == "root" else root / member
                if member == "root":
                    root.rmdir()
                target.parent.mkdir(parents=True, exist_ok=True)
                target.symlink_to(target.name)
                status, result = self.doctor(root)
                self.assertEqual(status, 1)
                self.assertFalse(result["ok"])
                self.assertTrue(target.is_symlink())

    def test_config_parent_file_is_reported_as_a_conflict(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "config").write_text("preserve")
            status, result = self.doctor(root)
            self.assertEqual(status, 1)
            self.assertEqual(result["checks"]["config"], "not_file")
            self.assertEqual((root / "config").read_text(), "preserve")

    def test_full_source_retains_single_category_support(self):
        for plural, body in (("skills", "SKILL.md"), ("experts", "PLAYBOOK.md")):
            with self.subTest(plural=plural), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                source = base / "snapshot"
                package = source / plural / "synthetic"
                package.mkdir(parents=True)
                (package / body).write_text("# Demo\nSummarize supplied text.\n")
                result = ReviewedLibrary(base / "data").prepare_workbuddy(source)
                self.assertEqual(result["total"], 1)
                self.assertEqual(result["needs_review"], 1)
                self.assertEqual(result["admitted"], 0)
                self.assertFalse((base / "data/library").exists())

    def test_full_source_rejects_symlinked_collections_without_writes(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base / "snapshot"
            (source / "skills/demo").mkdir(parents=True)
            (source / "skills/demo/SKILL.md").write_text("# Demo\nSupplied text only.\n")
            (source / "experts").symlink_to("experts")
            with self.assertRaises(ValueError):
                ReviewedLibrary(base / "data").prepare_workbuddy(source)
            self.assertFalse((base / "data").exists())

    def test_full_snapshot_rejects_wrong_entry_without_admission(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            selected = base / "selected"
            selected.mkdir()
            (selected / "SKILL.md").write_text("# Selected\nSummarize supplied text.\n")
            service = ReviewedLibrary(base / "data")
            with self.assertRaisesRegex(ValueError, "experts/.*skills/"):
                service.prepare_workbuddy(selected)
            self.assertFalse((base / "data/library").exists())
            result = service.prepare(selected, "skill")
            self.assertEqual(result["status"], "needs_review")
            self.assertFalse(result["formal_library_entry"])

    def test_empty_snapshot_does_not_report_a_successful_zero_batch(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            (base / "snapshot/skills").mkdir(parents=True)
            (base / "snapshot/experts").mkdir()
            with self.assertRaisesRegex(ValueError, "no Skill or Expert"):
                ReviewedLibrary(base / "data").prepare_workbuddy(base / "snapshot")

    def test_full_source_is_not_limited_to_ten_recommendations(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            source = base / "snapshot"
            (source / "experts").mkdir(parents=True)
            for number in range(12):
                package = source / "skills" / f"synthetic-{number}"
                package.mkdir(parents=True)
                (package / "SKILL.md").write_text(f"# Synthetic {number}\nSummarize supplied text.\n")
            result = ReviewedLibrary(base / "data").prepare_workbuddy(source)
            self.assertEqual(result["total"], 12)
            self.assertEqual(result["needs_review"], 12)
            self.assertEqual(result["admitted"], 0)
            self.assertFalse((base / "data/library").exists())
