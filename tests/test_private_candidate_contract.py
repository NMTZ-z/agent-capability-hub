"""Additional clean-root release invariants, using synthetic review records only."""
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ach.registry.store import CapabilityStore
from ach.reviewed_library import ReviewedLibrary
from tests.test_reviewed_library import clean_review


def snapshot(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


class PrivateCandidateContractTests(unittest.TestCase):
    def test_failed_new_admission_preserves_preexisting_library_and_index(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            service = ReviewedLibrary(base / "home")
            for ident in ("existing", "incoming"):
                source = base / ident
                source.mkdir()
                (source / "SKILL.md").write_text(f"# {ident}\nSummarize supplied notes only.\n")
            original = service.prepare(base / "existing")
            self.assertEqual(service.submit(original["import_id"], clean_review(service.request(original["import_id"])))["status"], "admitted")
            before = snapshot(base / "home/library")
            incoming = service.prepare(base / "incoming")
            rebuild = CapabilityStore.rebuild
            calls = []

            def fail_once(store, items):
                calls.append(True)
                if len(calls) == 1:
                    raise RuntimeError("controlled release rollback")
                return rebuild(store, items)

            with patch.object(CapabilityStore, "rebuild", fail_once):
                result = service.submit(incoming["import_id"], clean_review(service.request(incoming["import_id"])))
            self.assertEqual(result["status"], "admission_failed")
            self.assertEqual(snapshot(base / "home/library"), before)
            self.assertEqual(ReviewedLibrary(base / "home").read("existing", "skill")["body"],
                             (base / "existing/SKILL.md").read_text())
            with sqlite3.connect(base / "home/registry/capabilities.db") as database:
                self.assertEqual(database.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(database.execute("SELECT id FROM capabilities").fetchall(), [("existing",)])
