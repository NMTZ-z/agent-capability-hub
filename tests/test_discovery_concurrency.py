"""Discovery readers share verification, never stale grants."""
from concurrent.futures import ThreadPoolExecutor
import threading
import unittest
from unittest.mock import patch

from tests import test_review_choice_query_snapshot as fixtures


class ConcurrentDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.ReviewChoiceQuerySnapshotTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.library = self.fixture.service
        self.library.prepare_discovery()
        (self.library.base / ".test-change").touch()

    def test_valid_cache_readers_do_not_queue_behind_each_other(self):
        from ach.local_git_source import observe_tree

        self.library.prepare_discovery()
        overlap = threading.Barrier(2)

        def concurrent_read(directory):
            overlap.wait(timeout=3)
            return observe_tree(directory)

        with patch("ach.local_git_source.observe_tree", concurrent_read), ThreadPoolExecutor(2) as pool:
            readers = [pool.submit(self.library.discovery_rows) for _ in range(2)]
            self.assertTrue(all(reader.result() for reader in readers))

    def test_one_full_verification_per_changed_catalog(self):
        gate = threading.Barrier(10)
        overlap = threading.Event()
        search = self.library.search

        def delayed(*args, **kwargs):
            if verify.call_count > 1:
                overlap.set()
            overlap.wait(.3)
            return search(*args, **kwargs)

        def reader(_):
            gate.wait(timeout=5)
            return self.library.discovery_rows()

        with patch.object(self.library, "search", side_effect=delayed) as verify:
            with ThreadPoolExecutor(10) as pool:
                results = list(pool.map(reader, range(10)))
        self.assertEqual(verify.call_count, 1)
        self.assertTrue(results[0])
        self.assertTrue(all(rows == results[0] for rows in results))

    def test_withdrawal_before_publish_invalidates_refresh_and_waiting_readers(self):
        ready, release = threading.Event(), threading.Event()
        search = self.library.search

        def delayed(*args, **kwargs):
            rows = search(*args, **kwargs)
            ready.set()
            self.assertTrue(release.wait(10))
            return rows

        with patch.object(self.library, "search", side_effect=delayed), ThreadPoolExecutor(2) as pool:
            first = pool.submit(self.library.discovery_rows)
            try:
                self.assertTrue(ready.wait(10))
                waiting = pool.submit(self.library.discovery_rows)
                self.assertTrue(self.library.withdraw(self.fixture.job_id)["withdrawn"])
            finally:
                release.set()
            with self.assertRaisesRegex(ValueError, "changed during discovery"):
                first.result(timeout=10)
            self.assertEqual(waiting.result(timeout=10), [])
        self.assertEqual(self.library.discovery_rows(), [])
