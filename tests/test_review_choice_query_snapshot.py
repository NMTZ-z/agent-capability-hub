"""Query-scoped source verification; all Git sources are synthetic and offline."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import threading
import unittest
from unittest.mock import patch

from ach.maintainer_library import HostDecision
from ach.maintainer_results import digest
from ach.local_git_source import LocalGitSnapshot
from ach.planning import resolve_task_response
from ach.remote_git_source import SharedRemoteSnapshot
from ach.review_catalog import build_review_release
from ach.review_choice_library import ReviewChoiceLibrary
from tests.test_maintainer_library import commit, git
from tests.test_review_catalog import minimal_catalog


class ReviewChoiceQuerySnapshotTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.temporary = tempfile.TemporaryDirectory(prefix="ach-query-snapshot-", dir="/private/tmp")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.repo = self.base / "source"
        self.repo.mkdir()
        git(self.repo, "init", "--template=")
        self.catalog = minimal_catalog()
        self.ids = [item["asset_id"] for item in self.catalog["items"]]
        for asset_id in self.ids:
            package = self.repo / asset_id
            package.mkdir(parents=True)
            guide = "SKILL.md" if asset_id.startswith("skills/") else "PLAYBOOK.md"
            (package / guide).write_text(f"# {asset_id}\nSynthetic guidance only.\n", encoding="utf-8")
        source_commit = commit(self.repo)
        self.catalog["source"] = {
            "repository": "https://github.com/fixture/query-snapshot",
            "commit": source_commit,
        }
        for item in self.catalog["items"]:
            item["review_version"] = source_commit
        self.manifest = build_review_release(
            self.catalog, release_id="query-snapshot", publisher="Fixture", statement="Synthetic offline query"
        )
        self.root = self.base / "data"
        self.service = ReviewChoiceLibrary(
            self.root, consent_handler=lambda _: HostDecision(True, "synthetic-query"),
            source_transport=self._copy_synthetic_git_objects,
        )
        self.job_id = self.service.choose(
            self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids
        )["job_id"]
        result = self.service.resume(self.job_id, fetch_remote=True)
        self.assertEqual(result["package_configured"], len(self.ids))

    def _copy_synthetic_git_objects(self, source, snapshot):
        origin = self.repo / ".git" / "objects"
        destination = snapshot.cache / "objects"
        for current, _, names in os.walk(origin):
            for name in names:
                path = Path(current) / name
                target = destination / path.relative_to(origin)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
        return {"synthetic": True, "network_attempted": False}

    def source_acquire_calls(self, operation):
        calls = []
        original = SharedRemoteSnapshot.acquire

        def counted(manager, *args, **kwargs):
            calls.append(manager.key)
            return original(manager, *args, **kwargs)

        with patch.object(SharedRemoteSnapshot, "acquire", counted):
            result = operation()
        return result, calls

    def test_capabilities_verifies_shared_source_once_per_query(self):
        capabilities, calls = self.source_acquire_calls(self.service.capabilities)
        self.assertEqual(len(capabilities), len(self.ids))
        self.assertEqual(len(set(calls)), 1)
        self.assertEqual(len(calls), 1)

    def test_search_verifies_shared_source_once_even_for_no_match(self):
        matches, calls = self.source_acquire_calls(lambda: self.service.search("unmatched-query"))
        self.assertEqual(matches, [])
        self.assertEqual(len(set(calls)), 1)
        self.assertEqual(len(calls), 1)

    def test_status_hashes_each_package_and_shared_git_source_once(self):
        original = self.service._verify_complete
        with patch.object(self.service, "_verify_complete", wraps=original) as verify:
            status, calls = self.source_acquire_calls(lambda: self.service.status(self.job_id))
        self.assertEqual(status["package_configured"], len(self.ids))
        self.assertCountEqual([call.args[0] for call in verify.call_args_list], self.ids)
        self.assertEqual(len(calls), 1)

    def test_status_discards_package_changed_after_its_full_verification(self):
        original = self.service._verify_complete
        changed = False

        def verify_then_modify(item_id, *args):
            nonlocal changed
            result = original(item_id, *args)
            if not changed:
                guide = result[2] / result[1]["entry_path"]
                raw = guide.read_bytes()
                guide.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
                changed = True
            return result

        with patch.object(self.service, "_verify_complete", side_effect=verify_then_modify):
            with self.assertRaisesRegex(ValueError, "package changed during query"):
                self.service.status(self.job_id)
        self.assertTrue(changed)

    def test_resume_refusal_returns_status_while_reusing_admission_lock(self):
        refused_service = ReviewChoiceLibrary(
            self.base / "uncached-data",
            consent_handler=lambda _: HostDecision(True, "synthetic-uncached"),
            source_transport=lambda *_args, **_kwargs: self.fail("fetch must remain unused"),
        )
        job = refused_service.choose(
            self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids
        )["job_id"]
        result = refused_service.resume(job, fetch_remote=False)
        self.assertEqual(result["last_acquisition"]["status"], "needs_explicit_fetch")
        self.assertEqual(result["acquisition_counts"]["pending_retry"], len(self.ids))

    def test_standalone_read_still_revalidates_its_source(self):
        original = self.service._load
        loads = []

        def counted(job_id):
            loads.append(job_id)
            return original(job_id)

        with patch.object(self.service, "_load", side_effect=counted):
            _, calls = self.source_acquire_calls(lambda: self.service.read("fixture-0", "skill"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(loads, [self.job_id])

    def test_query_reuses_loaded_manifest_and_selection_per_job(self):
        original = self.service._load
        loads = []

        def counted(job_id):
            loads.append(job_id)
            return original(job_id)

        with patch.object(self.service, "_load", side_effect=counted):
            values = self.service.capabilities()

        self.assertEqual(len(values), len(self.ids))
        self.assertEqual(loads, [self.job_id, self.job_id])

    def test_public_status_uses_query_metadata_and_tree_view_per_validation(self):
        original_load = self.service._load
        original_tree = LocalGitSnapshot.tree
        loads, tree_reads = [], []

        def counted_load(job_id):
            loads.append(job_id)
            return original_load(job_id)

        def counted_tree(snapshot, oid):
            tree_reads.append((snapshot.cache, oid))
            return original_tree(snapshot, oid)

        with patch.object(self.service, "_load", side_effect=counted_load), \
                patch.object(LocalGitSnapshot, "tree", counted_tree):
            status = self.service.status(self.job_id)

        self.assertEqual(status["package_configured"], len(self.ids))
        self.assertEqual(loads, [self.job_id] * 3)
        self.assertEqual(len(tree_reads), 3)

    def test_query_caches_git_tree_anchors_for_repeated_package_previews(self):
        original = LocalGitSnapshot.tree
        tree_reads = []

        def counted(snapshot, oid):
            tree_reads.append((snapshot.cache, oid))
            return original(snapshot, oid)

        with patch.object(LocalGitSnapshot, "tree", counted):
            values = self.service.capabilities()

        self.assertEqual(len(values), len(self.ids))
        self.assertEqual(len(tree_reads), 3)

    def test_resolver_batches_package_inventories_without_reusing_the_next_query(self):
        original = subprocess.Popen
        inventories = []

        def counted(command, **kwargs):
            if "ls-tree" in command and "-l" in command:
                inventories.append(command)
            return original(command, **kwargs)

        with patch("subprocess.Popen", side_effect=counted):
            first = resolve_task_response(self.root, "Use @fixture-0 for this task.", agent="codex")
            self.assertEqual([(item["type"], item["id"]) for item in first["selected"]],
                             [("skill", "fixture-0")])
            self.assertEqual(first["selected"][0]["read_binding"]["manifest_digest"], self.job_id)
            self.assertFalse(first["selected"][0]["execution_authorized"])
            self.assertEqual(len(inventories), 1)
            second = resolve_task_response(self.root, "Use @fixture-0 for this task.", agent="codex")
            self.assertEqual(second, first)
            self.assertEqual(len(inventories), 2)

    def test_query_tree_view_is_discarded_after_each_query(self):
        original = LocalGitSnapshot.tree
        tree_reads = []

        def counted(snapshot, oid):
            tree_reads.append((snapshot.cache, oid))
            return original(snapshot, oid)

        with patch.object(LocalGitSnapshot, "tree", counted):
            self.service.capabilities()
            self.service.capabilities()

        self.assertEqual(len(tree_reads), 6)

    def test_query_context_from_another_library_instance_is_not_reused(self):
        other = ReviewChoiceLibrary(self.root, source_transport=self._copy_synthetic_git_objects)
        original = other._load
        loads = []

        def counted(job_id):
            loads.append(job_id)
            return original(job_id)

        with patch.object(other, "_load", side_effect=counted):
            value = self.service._query(lambda: other.read("fixture-0", "skill"), job_id=self.job_id)

        self.assertIn("Synthetic guidance", value["body"])
        self.assertEqual(loads, [self.job_id])

    def test_query_context_is_cleared_when_final_reconciliation_raises(self):
        from ach.review_choice_library import _ACTIVE_REVIEW_CHOICE_QUERY
        with patch.object(self.service, "_finish_query", side_effect=ValueError("synthetic final failure")):
            with self.assertRaisesRegex(ValueError, "synthetic final failure"):
                self.service.capabilities()

        self.assertIsNone(_ACTIVE_REVIEW_CHOICE_QUERY.get())
        original = self.service._load
        loads = []

        def counted(job_id):
            loads.append(job_id)
            return original(job_id)

        with patch.object(self.service, "_load", side_effect=counted):
            self.service.read("fixture-0", "skill")
        self.assertEqual(loads, [self.job_id])

    def test_manifest_change_during_query_discards_the_whole_result(self):
        first_read = threading.Event()
        continue_query = threading.Event()
        original = self.service.read

        def pause_after_first(capability_id, capability_type):
            value = original(capability_id, capability_type)
            if not first_read.is_set():
                first_read.set()
                if not continue_query.wait(5):
                    raise TimeoutError("test did not resume query")
            return value

        manifest_path = self.service._job(self.job_id) / "manifest.json"
        with patch.object(self.service, "read", side_effect=pause_after_first):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.service.capabilities)
                self.assertTrue(first_read.wait(5))
                changed = json.loads(manifest_path.read_text(encoding="utf-8"))
                changed["release_id"] = "changed-during-query"
                manifest_path.write_text(json.dumps(changed), encoding="utf-8")
                continue_query.set()
                with self.assertRaisesRegex(ValueError, "selection changed during query"):
                    future.result(timeout=10)

    def test_concurrent_withdrawal_discards_the_whole_capability_snapshot(self):
        first_read = threading.Event()
        continue_query = threading.Event()
        original = self.service.read
        original_verify = self.service._verify_complete
        reads = 0
        reads_lock = threading.Lock()
        verified = []

        def count_verify(*args, **kwargs):
            verified.append(args[0])
            return original_verify(*args, **kwargs)

        def pause_after_first(capability_id, capability_type):
            nonlocal reads
            value = original(capability_id, capability_type)
            with reads_lock:
                reads += 1
                first = reads == 1
            if first:
                first_read.set()
                if not continue_query.wait(5):
                    raise TimeoutError("test did not resume query")
            return value

        with patch.object(self.service, "read", side_effect=pause_after_first), \
                patch.object(self.service, "_verify_complete", side_effect=count_verify):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.service.capabilities)
                self.assertTrue(first_read.wait(5))
                withdrawn = self.service.withdraw(self.job_id)
                self.assertTrue(withdrawn["withdrawn"])
                continue_query.set()
                with self.assertRaisesRegex(ValueError, "changed during query"):
                    future.result(timeout=10)
        self.assertEqual(len(verified), 1)

    def test_source_change_during_query_discards_the_whole_search_result(self):
        first_read = threading.Event()
        continue_query = threading.Event()
        original = self.service.read
        reads = 0
        reads_lock = threading.Lock()

        def pause_after_first(capability_id, capability_type):
            nonlocal reads
            value = original(capability_id, capability_type)
            with reads_lock:
                reads += 1
                first = reads == 1
            if first:
                first_read.set()
                if not continue_query.wait(5):
                    raise TimeoutError("test did not resume query")
            return value

        manager = SharedRemoteSnapshot(self.service.base / "sources", self.manifest["source"])
        snapshot_receipt = manager.cache / "ach-snapshot.json"
        with patch.object(self.service, "read", side_effect=pause_after_first):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(lambda: self.service.search("synthetic"))
                self.assertTrue(first_read.wait(5))
                record = json.loads(snapshot_receipt.read_text(encoding="utf-8"))
                record["root_tree"] = "0" * 40
                snapshot_receipt.write_text(json.dumps(record), encoding="utf-8")
                continue_query.set()
                with self.assertRaisesRegex(ValueError, "source changed during query"):
                    future.result(timeout=10)

    def test_same_size_source_change_with_restored_mtime_is_rejected(self):
        manager = SharedRemoteSnapshot(self.service.base / "sources", self.manifest["source"])
        git_object = next(path for path in (manager.cache / "objects").glob("*/*") if path.is_file())
        original = self.service.read
        modified = False

        def read_then_modify(*args, **kwargs):
            nonlocal modified
            value = original(*args, **kwargs)
            if not modified:
                before = git_object.stat()
                raw = git_object.read_bytes()
                git_object.write_bytes(bytes([raw[0] ^ 1]) + raw[1:])
                os.utime(git_object, ns=(before.st_atime_ns, before.st_mtime_ns))
                modified = True
            return value

        with patch.object(self.service, "read", side_effect=read_then_modify):
            with self.assertRaises(ValueError):
                self.service.search("synthetic")
        self.assertTrue(modified)

    def test_withdrawal_during_final_source_check_discards_the_whole_query(self):
        original = self.service._observe_query_source
        calls = 0
        withdrawn = []

        def withdraw_after_final_source_check(*args, **kwargs):
            nonlocal calls
            result = original(*args, **kwargs)
            calls += 1
            if calls == 2:
                withdrawn.append(self.service.withdraw(self.job_id))
            return result

        with patch.object(self.service, "_observe_query_source", withdraw_after_final_source_check):
            with self.assertRaisesRegex(ValueError, "changed during query"):
                self.service.capabilities()

        self.assertEqual(calls, 2)
        self.assertTrue(withdrawn[0]["withdrawn"])
        self.assertEqual(self.service.capabilities(), [])

    def test_local_source_change_during_query_discards_the_whole_result(self):
        catalog = minimal_catalog()
        source_commit = self.manifest["source"]["commit"]
        catalog["source"] = {"repository": self.repo.as_uri(), "commit": source_commit}
        for item in catalog["items"]:
            item["review_version"] = source_commit
        manifest = build_review_release(
            catalog, release_id="local-query-snapshot", publisher="Fixture",
            statement="Synthetic local query",
        )
        service = ReviewChoiceLibrary(
            self.base / "local-data", consent_handler=lambda _: HostDecision(True, "synthetic-local"),
        )
        job_id = service.choose(
            manifest, expected_digest=digest(manifest), selected_ids=self.ids,
        )["job_id"]
        service.resume(job_id, local_repository=self.repo)

        original = service.read
        source_object = (service._job(job_id) / "source.git" / "objects"
                         / source_commit[:2] / source_commit[2:])
        self.assertTrue(source_object.is_file())

        def remove_commit_after_first_read(capability_id, capability_type):
            value = original(capability_id, capability_type)
            source_object.unlink()
            return value

        with patch.object(service, "read", side_effect=remove_commit_after_first_read):
            with self.assertRaisesRegex(ValueError, "source changed during query"):
                service.capabilities()

        self.assertEqual(service.capabilities(), [])

    def test_withdrawal_waits_for_final_entry_and_trust_reconciliation(self):
        trust_state_read = threading.Event()
        continue_scan = threading.Event()
        withdrawal_started = threading.Event()
        withdrawal_committed = threading.Event()
        original = self.service._query_job_state
        state_reads = 0
        state_reads_lock = threading.Lock()
        self.service.consent_handler = lambda _: (
            withdrawal_started.set() or HostDecision(True, "scan-lock-withdrawal")
        )

        def pause_after_job_state_read(job_id):
            nonlocal state_reads
            value = original(job_id)
            with state_reads_lock:
                state_reads += 1
                is_final_scan = state_reads == 2
            if is_final_scan:
                trust_state_read.set()
                if not continue_scan.wait(5):
                    raise TimeoutError("test did not resume final entry scan")
            return value

        def withdraw():
            result = self.service.withdraw(self.job_id)
            if result["withdrawn"]:
                withdrawal_committed.set()
            return result

        with patch.object(self.service, "_query_job_state", side_effect=pause_after_job_state_read):
            with ThreadPoolExecutor(max_workers=2) as pool:
                query = pool.submit(self.service.capabilities)
                self.assertTrue(trust_state_read.wait(5))
                withdrawal = pool.submit(withdraw)
                self.assertTrue(withdrawal_started.wait(5))
                try:
                    self.assertFalse(withdrawal_committed.wait(0.2))
                finally:
                    continue_scan.set()
                values = query.result(timeout=10)
                with self.assertRaisesRegex(ValueError, "admission writer is active"):
                    withdrawal.result(timeout=10)

        self.assertGreaterEqual(state_reads, 2)
        self.assertEqual(len(values), len(self.ids))
        self.assertTrue(self.service.withdraw(self.job_id)["withdrawn"])
        self.assertEqual(self.service.capabilities(), [])

    def test_busy_writer_cannot_turn_a_verified_card_into_a_false_miss(self):
        other = ReviewChoiceLibrary(self.root)
        with self.service._locked():
            with self.assertRaisesRegex(ValueError, "admission writer is active"):
                other.card("fixture-0", "skill")
        self.assertEqual(other.card("fixture-0", "skill")["id"], "fixture-0")

    def test_overlapping_readers_do_not_drop_verified_cards_or_block_final_checks(self):
        entered = threading.Event()
        release = threading.Event()
        verify = self.service._verify_complete

        def hold_first_read(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise TimeoutError("test reader did not resume")
            return verify(*args, **kwargs)

        other = ReviewChoiceLibrary(self.root)
        with patch.object(self.service, "_verify_complete", side_effect=hold_first_read):
            with ThreadPoolExecutor(max_workers=1) as pool:
                reader = pool.submit(self.service.read, "fixture-0", "skill")
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(len(other.search("")), len(self.ids))
                    self.assertEqual(len(other.capabilities()), len(self.ids))
                    self.assertEqual(other.read("fixture-0", "skill")["id"], "fixture-0")
                    with self.assertRaisesRegex(ValueError, "admission writer is active"):
                        self.service.withdraw(self.job_id)
                finally:
                    release.set()
                self.assertEqual(reader.result(timeout=10)["id"], "fixture-0")
        self.assertTrue(self.service.withdraw(self.job_id)["withdrawn"])
        self.assertEqual(other.search(""), [])

    def test_same_instance_concurrent_queries_keep_contexts_separate(self):
        first_query_read = threading.Event()
        continue_first_query = threading.Event()
        source_calls = []
        source_calls_lock = threading.Lock()
        original_acquire = SharedRemoteSnapshot.acquire
        original_read = self.service.read
        original_load = self.service._load
        load_calls = []
        paused = {"done": False}
        state_lock = threading.Lock()

        def counted_acquire(manager, *args, **kwargs):
            with source_calls_lock:
                source_calls.append(manager.key)
            return original_acquire(manager, *args, **kwargs)

        def pause_first_thread(capability_id, capability_type):
            value = original_read(capability_id, capability_type)
            should_pause = False
            with state_lock:
                if not paused["done"]:
                    paused["done"] = True
                    should_pause = True
            if should_pause:
                first_query_read.set()
                if not continue_first_query.wait(5):
                    raise TimeoutError("test did not resume first query")
            return value

        def counted_load(job_id):
            load_calls.append(job_id)
            return original_load(job_id)

        with patch.object(SharedRemoteSnapshot, "acquire", counted_acquire), \
                patch.object(self.service, "read", side_effect=pause_first_thread), \
                patch.object(self.service, "_load", side_effect=counted_load):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.service.capabilities)
                self.assertTrue(first_query_read.wait(5))
                second = pool.submit(self.service.capabilities)
                second_values = second.result(timeout=10)
                continue_first_query.set()
                first_values = first.result(timeout=10)
        self.assertEqual(len(first_values), len(self.ids))
        self.assertEqual(len(second_values), len(self.ids))
        self.assertEqual(len(source_calls), 2)
        self.assertEqual(len(set(source_calls)), 1)
        self.assertEqual(load_calls, [self.job_id] * 4)


if __name__ == "__main__":
    unittest.main()
