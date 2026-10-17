"""Admission writer exclusion and recovery without retrying an uncertain write."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from ach.reviewed_library import ReviewedLibrary


class AdmissionLockTests(unittest.TestCase):
    def test_excludes_live_writer_and_recovers_after_process_death(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "home"
            source = Path(temporary) / "guide"
            source.mkdir()
            (source / "SKILL.md").write_text("# Guide\nCompare supplied evidence and state uncertainties.\n")
            code = """
import sys
from pathlib import Path
from ach.reviewed_library import ReviewedLibrary
with ReviewedLibrary(Path(sys.argv[1]))._locked():
    print('locked', flush=True)
    sys.stdin.read()
"""
            child = subprocess.Popen([sys.executable, "-c", code, str(root)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.stdout.readline().strip(), "locked")
                with self.assertRaisesRegex(ValueError, "writer is active"):
                    ReviewedLibrary(root).prepare(source)
                child.kill()
                child.communicate(timeout=10)
                # This is a new operation after a known dead worker, not an automatic
                # retry of a possibly committed import. No stale file removal required.
                self.assertEqual(ReviewedLibrary(root).prepare(source)["status"], "needs_review")
            finally:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=10)

    def test_exception_releases_writer(self):
        with tempfile.TemporaryDirectory() as temporary:
            service = ReviewedLibrary(Path(temporary))
            with self.assertRaisesRegex(RuntimeError, "controlled failure"):
                with service._locked():
                    raise RuntimeError("controlled failure")
            with service._locked():
                pass
