"""A hot listing still has to prove the items it returns are current."""
import os
import unittest
from unittest.mock import patch

from ach import local_git_source
from tests import test_review_choice_query_snapshot as fixtures


class IncrementalDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.ReviewChoiceQuerySnapshotTests()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.lib = self.f.service
        self.item = self.f.ids[0]
        self.path = self.lib._entry(self.item)
        self.lib.prepare_discovery()

    def page(self):
        return self.lib.discover(lambda view: {"items": [
            {"id": row.capability.id, "type": row.capability.type} for row in view.rows
        ]})["items"]

    def test_unrelated_marker_and_hot_page_skip_global_verification(self):
        original = local_git_source.observe_tree
        with patch.object(local_git_source, "observe_tree", wraps=original) as observed, \
                patch.object(self.lib, "_verify_complete", wraps=self.lib._verify_complete) as verify:
            self.assertTrue(self.page())
            (self.lib.base / ".note").touch()
            self.assertTrue(self.page())
            self.assertFalse(verify.called)
            self.assertNotIn(self.lib.base, [c.args[0] for c in observed.call_args_list])

    def test_change_only_revalidates_the_affected_receipt(self):
        (self.path / "entry.json").touch()
        with patch.object(self.lib, "_verify_complete", wraps=self.lib._verify_complete) as verify:
            self.assertTrue(self.page())
            self.assertEqual([c.args[0] for c in verify.call_args_list], [self.item])

    def test_same_mtime_body_tamper_cannot_escape_the_publication_check(self):
        guide = self.path / "complete/SKILL.md"
        st = guide.stat()
        old = guide.read_bytes()
        guide.write_bytes(b"!" + old[1:])
        os.utime(guide, ns=(st.st_atime_ns, st.st_mtime_ns))
        ident = self.item.split("/")[1]
        self.assertNotIn(ident, [r["id"] for r in self.page()])
        with self.assertRaises(ValueError):
            self.lib.card(ident, "skill")
        guide.write_bytes(old)
        self.assertIn(ident, [r.capability.id for r in self.lib.discovery_rows()])

    def test_withdrawal_from_another_instance_while_ranking_fails_closed(self):
        def rank(view):
            self.assertTrue(view.rows)
            type(self.lib)(self.f.root, consent_handler=self.lib.consent_handler).withdraw(self.f.job_id)
            return {"selected": [{"type": "skill", "id": self.item.split("/")[1]}]}

        with self.assertRaisesRegex(ValueError, "changed during"):
            self.lib.discover(rank)
        self.assertEqual(self.page(), [])

    def test_tree_decoding_reuses_only_identical_bytes(self):
        from unittest.mock import Mock
        from ach.remote_git_source import SharedRemoteSnapshot, relative_path

        snapshot = Mock()
        record = b"100644 blob " + b"a" * 40 + b"\tsample/file.txt\0"
        snapshot._git.side_effect = [record, record, record + record]
        with patch("ach.remote_git_source.relative_path", wraps=relative_path) as validate:
            _, entries = SharedRemoteSnapshot._index(snapshot)
            entries[0]["path"] = "mutated"
            _, fresh = SharedRemoteSnapshot._index(snapshot)
            self.assertEqual(fresh[0]["path"], "sample/file.txt")
            self.assertEqual(validate.call_count, 1)
            with self.assertRaisesRegex(ValueError, "duplicate source path"):
                SharedRemoteSnapshot._index(snapshot)
        self.assertEqual(snapshot._git.call_count, 3)
        self.assertEqual(snapshot.root_tree.call_count, 3)

    def test_overlapping_cards_share_source_but_verify_each_package(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from ach.remote_git_source import SharedRemoteSnapshot
        from ach.review_package_source import verify_package

        gate = threading.Barrier(2)
        overlap = threading.Event()
        acquire = SharedRemoteSnapshot.acquire
        calls = []

        def delayed(manager, **kwargs):
            calls.append(manager.key)
            if len(calls) > 1:
                overlap.set()
            overlap.wait(.4)
            return acquire(manager, **kwargs)

        def read(item):
            group, name = item.split("/")
            gate.wait(5)
            return self.lib.card(name, group[:-1])

        with (patch.object(SharedRemoteSnapshot, "acquire", delayed),
              patch("ach.review_choice_library.verify_package", wraps=verify_package) as verify):
            with ThreadPoolExecutor(2) as pool:
                cards = list(pool.map(read, self.f.ids[:2]))
            self.assertEqual([row["id"] for row in cards], [key.split("/")[1] for key in self.f.ids[:2]])
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(len(calls), 1)
            self.lib.card(self.item.split("/")[1], "skill")
            self.assertEqual(len(calls), 2)
            self.assertEqual(verify.call_count, 3)

    def test_source_changed_inside_acquisition_cannot_authorize_a_card(self):
        from ach.remote_git_source import SharedRemoteSnapshot

        acquire = SharedRemoteSnapshot.acquire

        def changed(manager, **kwargs):
            result = acquire(manager, **kwargs)
            (manager.cache / "ach-snapshot.json").touch()
            return result

        with patch.object(SharedRemoteSnapshot, "acquire", changed):
            with self.assertRaises(ValueError):
                self.lib.card(self.item.split("/")[1], "skill")
