"""Synthetic local Git source-update preparation; no upstream network."""
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ach.maintainer_library import HostDecision
from ach.maintainer_results import digest
from ach.local_git_source import LocalGitSnapshot
from ach.review_catalog import build_review_release
from ach.review_choice_library import ReviewChoiceLibrary
from ach.remote_git_source import SharedRemoteSnapshot
from ach.source_updates import ReviewChoiceSourceUpdates
from tests.test_maintainer_library import commit, git
from tests.test_review_catalog import minimal_catalog


class SourceUpdateTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ach-source-updates-", dir="/private/tmp")
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name)
        self.repo = self.base / "source"
        self.repo.mkdir()
        git(self.repo, "init", "--template=")
        self.catalog = minimal_catalog()
        self.ids = [item["asset_id"] for item in self.catalog["items"]]
        for item_id in self.ids:
            package = self.repo / item_id
            package.mkdir(parents=True)
            guide = "SKILL.md" if item_id.startswith("skills/") else "PLAYBOOK.md"
            (package / guide).write_text(f"# {item_id} V1\nSynthetic guidance.\n", encoding="utf-8")
        (self.repo / "skills/fixture-0/requirements.txt").write_text("old-dependency==1\n", encoding="utf-8")
        (self.repo / "skills/fixture-0/LICENSE").write_text("Synthetic license V1.\n", encoding="utf-8")
        self.v1_commit = commit(self.repo)
        self.catalog["source"] = {"repository": self.repo.as_uri(), "commit": self.v1_commit}
        for item in self.catalog["items"]:
            item["review_version"] = self.v1_commit
        self.manifest = build_review_release(
            self.catalog, release_id="source-update-v1", publisher="Fixture",
            statement="Synthetic local V1 review",
        )
        self.service = ReviewChoiceLibrary(
            self.base / "data", consent_handler=lambda _: HostDecision(True, "synthetic-v1"),
        )
        self.job_id = self.service.choose(
            self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids,
        )["job_id"]
        self.service.resume(self.job_id, local_repository=self.repo)

    def make_v2(self):
        (self.repo / "skills/fixture-0/SKILL.md").write_text(
            "# skills/fixture-0 V2\nChanged guidance.\n", encoding="utf-8")
        (self.repo / "skills/fixture-0/requirements.txt").write_text(
            "new-dependency==2\n", encoding="utf-8")
        (self.repo / "skills/fixture-0/LICENSE").write_text(
            "Synthetic license V2.\n", encoding="utf-8")
        shutil.rmtree(self.repo / "experts/fixture-1")
        new_package = self.repo / "skills/fixture-new"
        new_package.mkdir()
        (new_package / "SKILL.md").write_text("# New synthetic skill\n", encoding="utf-8")
        return commit(self.repo)

    def test_concurrent_preparation_is_rejected_while_status_and_v1_stay_readable(self):
        v2_commit = self.make_v2()
        entered, finish = Event(), Event()
        original = ReviewChoiceSourceUpdates._tree_inventory

        def pause(snapshot):
            entered.set()
            if not finish.wait(10):
                raise TimeoutError("synthetic preparation did not resume")
            return original(snapshot)

        with patch.object(ReviewChoiceSourceUpdates, '_tree_inventory', staticmethod(pause)):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(ReviewChoiceSourceUpdates(self.service).prepare,
                                      self.job_id, v2_commit, local_repository=self.repo)
                try:
                    self.assertTrue(entered.wait(10))
                    peer = ReviewChoiceSourceUpdates(ReviewChoiceLibrary(self.service.root))
                    with self.assertRaisesRegex(ValueError, 'writer is active'):
                        peer.prepare(self.job_id, v2_commit, local_repository=self.repo)
                    self.assertIn('V1', self.service.read('fixture-0', 'skill')['body'])
                finally:
                    finish.set()
                result = pending.result(timeout=15)
        self.assertEqual(result['state'], 'prepared')
        self.assertEqual(ReviewChoiceSourceUpdates(self.service).status(result['update_id'])['state'], 'prepared')

    def test_prepare_returns_compact_package_diff_and_keeps_v1_active(self):
        v2_commit = self.make_v2()
        stager = ReviewChoiceSourceUpdates(self.service)

        summary = stager.prepare(self.job_id, v2_commit, local_repository=self.repo)

        self.assertEqual(summary["state"], "prepared")
        self.assertEqual(summary["counts"], {
            "added": 1, "modified": 1, "deleted": 1, "unchanged": 2,
        })
        self.assertEqual(len(summary["v1"]["root_tree"]), 40)
        self.assertEqual(len(summary["v2"]["root_tree"]), 40)
        self.assertNotIn("items", summary)
        self.assertFalse(summary["approved"])
        self.assertFalse(summary["enabled"])
        page = stager.items(summary["update_id"], offset=0, limit=20)
        by_id = {item["id"]: item for item in page["items"]}
        changed = by_id["skills/fixture-0"]
        self.assertEqual(changed["change"], "modified")
        self.assertEqual(changed["previous_review"]["version"], self.v1_commit)
        self.assertEqual(changed["v2_review_status"], "unknown_requires_new_review")
        self.assertEqual(changed["dependency_evidence"]["state"], "changed")
        self.assertEqual(changed["dependency_evidence"]["files"][0]["path"], "requirements.txt")
        self.assertNotEqual(changed["dependency_evidence"]["files"][0]["v1_blob_oid"],
                            changed["dependency_evidence"]["files"][0]["v2_blob_oid"])
        self.assertEqual(changed["license_evidence"]["state"], "changed")
        self.assertEqual(by_id["skills/fixture-new"]["change"], "added")
        self.assertEqual(by_id["skills/fixture-new"]["v2_review_status"], "unknown_requires_new_review")
        self.assertEqual(by_id["experts/fixture-1"]["change"], "deleted")
        self.assertEqual(by_id["experts/fixture-3"]["dependency_evidence"]["state"], "unknown")
        self.assertEqual(by_id["experts/fixture-3"]["change"], "unchanged")
        self.assertEqual(by_id["experts/fixture-3"]["previous_review"]["version"], self.v1_commit)
        self.assertEqual(by_id["experts/fixture-3"]["v2_review_status"], "unknown_requires_new_review")
        first_page = stager.items(summary["update_id"], offset=0, limit=2)
        second_page = stager.items(summary["update_id"], offset=2, limit=2)
        self.assertEqual(first_page["total"], 5)
        self.assertEqual(len(first_page["items"]), 2)
        self.assertEqual(len(second_page["items"]), 2)
        self.assertEqual(stager.status(summary["update_id"])["state"], "prepared")
        self.assertEqual(self.service.status(self.job_id)["package_configured"], len(self.ids))
        self.assertIn("V1", self.service.read("fixture-0", "skill")["body"])

    def test_remote_update_never_fetches_implicitly_and_prepares_only_inside_candidate_root(self):
        transport_calls = []

        def copy_local_objects(source, snapshot):
            transport_calls.append(source["commit"])
            origin = self.repo / ".git" / "objects"
            destination = snapshot.cache / "objects"
            for current, _, names in os.walk(origin):
                for name in names:
                    path = Path(current) / name
                    target = destination / path.relative_to(origin)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, target)
            return {"synthetic": True, "network_attempted": False}

        remote_catalog = minimal_catalog()
        remote_catalog["source"] = {
            "repository": "https://github.com/fixture/source-updates",
            "commit": self.v1_commit,
        }
        for item in remote_catalog["items"]:
            item["review_version"] = self.v1_commit
        remote_manifest = build_review_release(
            remote_catalog, release_id="remote-v1", publisher="Fixture",
            statement="Synthetic local object transport",
        )
        service = ReviewChoiceLibrary(
            self.base / "remote-data", consent_handler=lambda _: HostDecision(True, "synthetic-remote-v1"),
            source_transport=copy_local_objects,
        )
        job_id = service.choose(
            remote_manifest, expected_digest=digest(remote_manifest), selected_ids=self.ids,
        )["job_id"]
        service.resume(job_id, fetch_remote=True)
        self.assertEqual(transport_calls, [self.v1_commit])

        v2_commit = self.make_v2()
        stager = ReviewChoiceSourceUpdates(service)
        pending = stager.prepare(job_id, v2_commit)
        self.assertEqual(pending["state"], "needs_explicit_fetch")
        self.assertEqual(stager.status(pending["update_id"])["last_failure"]["code"],
                         "needs_explicit_fetch")
        self.assertEqual(stager.items(pending["update_id"])["items"], [])
        self.assertEqual(transport_calls, [self.v1_commit])

        prepared = stager.prepare(job_id, v2_commit, fetch_remote=True)
        self.assertEqual(prepared["state"], "prepared")
        self.assertEqual(transport_calls, [self.v1_commit, v2_commit])
        self.assertFalse(prepared["network_attempted"])
        self.assertTrue(prepared["candidate_root"].startswith(".review-choice-library/source-updates/"))
        self.assertEqual(service.status(job_id)["package_configured"], len(self.ids))

    def test_source_mutation_during_diff_leaves_failure_receipt_and_v1_intact(self):
        v2_commit = self.make_v2()
        stager = ReviewChoiceSourceUpdates(self.service)
        original = LocalGitSnapshot.tree
        removed = False

        def remove_v2_commit_after_tree_read(snapshot, tree_oid):
            nonlocal removed
            value = original(snapshot, tree_oid)
            if (not removed and snapshot.commit == v2_commit
                    and snapshot.cache.name == "snapshot-v2.git"):
                commit_object = (snapshot.cache / "objects" / v2_commit[:2] / v2_commit[2:])
                commit_object.unlink()
                removed = True
            return value

        with patch.object(LocalGitSnapshot, "tree", remove_v2_commit_after_tree_read):
            summary = stager.prepare(self.job_id, v2_commit, local_repository=self.repo)

        self.assertEqual(summary["state"], "failed")
        self.assertEqual(summary["last_failure"]["code"], "source_changed_during_update")
        self.assertIn("source changed during update preparation", summary["last_failure"]["detail"])
        self.assertEqual(self.service.status(self.job_id)["package_configured"], len(self.ids))
        self.assertIn("V1", self.service.read("fixture-0", "skill")["body"])

    def test_restricted_link_in_one_v1_package_does_not_cancel_other_diffs(self):
        repo = self.base / "link-source"
        repo.mkdir()
        git(repo, "init", "--template=")
        catalog = minimal_catalog()
        ids = [item["asset_id"] for item in catalog["items"]]
        for item_id in ids:
            package = repo / item_id
            package.mkdir(parents=True)
            guide = "SKILL.md" if item_id.startswith("skills/") else "PLAYBOOK.md"
            (package / guide).write_text(f"# {item_id} V1\n", encoding="utf-8")
        submodule_target = "skills/fixture-2/submodule"
        submodule_commit = commit(repo)
        (repo / "skills/fixture-2/unsafe-link").symlink_to("../fixture-0/SKILL.md")
        git(repo, "add", "skills/fixture-2/unsafe-link")
        git(repo, "update-index", "--add", "--cacheinfo",
            f"160000,{submodule_commit},{submodule_target}")
        git(repo, "-c", "user.name=Synthetic Fixture", "-c", "user.email=fixture@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "Synthetic restricted package V1")
        v1_commit = git(repo, "rev-parse", "HEAD")
        catalog["source"] = {"repository": repo.as_uri(), "commit": v1_commit}
        for item in catalog["items"]:
            item["review_version"] = v1_commit
        manifest = build_review_release(
            catalog, release_id="source-update-link-v1", publisher="Fixture",
            statement="Synthetic local V1 containing one Git symlink",
        )
        service = ReviewChoiceLibrary(
            self.base / "link-data", consent_handler=lambda _: HostDecision(True, "synthetic-link-v1"),
        )
        job_id = service.choose(
            manifest, expected_digest=digest(manifest), selected_ids=ids,
        )["job_id"]
        service.resume(job_id, local_repository=repo)
        (repo / "skills/fixture-0/SKILL.md").write_text("# fixture-0 V2\n", encoding="utf-8")
        v2_commit = commit(repo)
        if not git(repo, "ls-tree", v2_commit, submodule_target).startswith("160000 commit"):
            git(repo, "update-index", "--add", "--cacheinfo",
                f"160000,{submodule_commit},{submodule_target}")
            git(repo, "-c", "user.name=Synthetic Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "-m", "Retain synthetic submodule entry")
            v2_commit = git(repo, "rev-parse", "HEAD")

        summary = ReviewChoiceSourceUpdates(service).prepare(job_id, v2_commit, local_repository=repo)

        self.assertEqual(summary["state"], "prepared")
        self.assertEqual(summary["counts"], {"added": 0, "modified": 1, "deleted": 0, "unchanged": 3})
        by_id = {item["id"]: item for item in ReviewChoiceSourceUpdates(service).items(
            summary["update_id"], limit=20)["items"]}
        restricted = by_id["skills/fixture-2"]
        self.assertEqual(restricted["change"], "unchanged")
        self.assertEqual(restricted["v1_source_status"], "restricted")
        self.assertEqual(restricted["v2_source_status"], "restricted")
        expected_link = {
            "path": "unsafe-link", "mode": "120000",
            "oid": git(repo, "rev-parse", f"{v1_commit}:skills/fixture-2/unsafe-link").strip(),
        }
        expected_submodule = {"path": "submodule", "mode": "160000", "oid": submodule_commit}
        for side in ("v1", "v2"):
            self.assertEqual(restricted["unsupported_entries"][side], [expected_submodule, expected_link])
        self.assertEqual(by_id["skills/fixture-0"]["change"], "modified")
        self.assertEqual(service.status(job_id)["package_configured"], len(ids) - 1)

    def test_git_fsck_timeout_is_recorded_as_a_failed_attempt_and_keeps_v1(self):
        v2_commit = self.make_v2()
        original = LocalGitSnapshot._git

        def timeout_v2_fsck(snapshot, *args):
            if snapshot.cache.name == "snapshot-v2.git" and args[0] == "fsck":
                raise subprocess.TimeoutExpired(["git", "fsck"], 30)
            return original(snapshot, *args)

        stager = ReviewChoiceSourceUpdates(self.service)
        with patch.object(LocalGitSnapshot, "_git", timeout_v2_fsck):
            summary = stager.prepare(self.job_id, v2_commit, local_repository=self.repo)

        self.assertEqual(summary["state"], "failed")
        self.assertEqual(summary["last_failure"]["code"], "source_update_timeout")
        self.assertIn("timed out", summary["last_failure"]["detail"])
        status = stager.status(summary["update_id"])
        self.assertEqual(status["state"], "failed")
        self.assertEqual(status["last_failure"]["code"], "source_update_timeout")
        self.assertEqual(status["last_attempt"]["state"], "failed")
        self.assertEqual(self.service.status(self.job_id)["package_configured"], len(self.ids))
        self.assertIn("V1", self.service.read("fixture-0", "skill")["body"])

    def test_failed_diff_preserves_network_fact_from_offline_v2_receipt(self):
        v2_commit_holder = {"value": None}

        def offline_receipt_transport(source, snapshot):
            origin = self.repo / ".git" / "objects"
            destination = snapshot.cache / "objects"
            for current, _, names in os.walk(origin):
                for name in names:
                    path = Path(current) / name
                    target = destination / path.relative_to(origin)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(path, target)
            return {"synthetic": True, "network_attempted": False}

        catalog = minimal_catalog()
        catalog["source"] = {"repository": "https://github.com/fixture/receipt-substitute",
                              "commit": self.v1_commit}
        for item in catalog["items"]:
            item["review_version"] = self.v1_commit
        manifest = build_review_release(
            catalog, release_id="receipt-v1", publisher="Fixture",
            statement="Synthetic local object transport with receipt substitution",
        )
        service = ReviewChoiceLibrary(
            self.base / "receipt-data", consent_handler=lambda _: HostDecision(True, "synthetic-receipt-v1"),
            source_transport=offline_receipt_transport,
        )
        job_id = service.choose(manifest, expected_digest=digest(manifest), selected_ids=self.ids)["job_id"]
        service.resume(job_id, fetch_remote=True)
        v2_commit_holder["value"] = self.make_v2()
        original_inventory = ReviewChoiceSourceUpdates._tree_inventory
        original_acquire = SharedRemoteSnapshot.acquire

        def add_offline_receipt_fact(manager, *args, **kwargs):
            snapshot, receipt = original_acquire(manager, *args, **kwargs)
            if manager.source["commit"] == v2_commit_holder["value"]:
                receipt = {**receipt, "network_attempted": True}
            return snapshot, receipt

        def fail_v2_diff(snapshot):
            if snapshot.commit == v2_commit_holder["value"]:
                raise ValueError("synthetic diff failure after acquisition receipt")
            return original_inventory(snapshot)

        stager = ReviewChoiceSourceUpdates(service)
        with patch.object(ReviewChoiceSourceUpdates, "_tree_inventory", side_effect=fail_v2_diff), \
                patch.object(SharedRemoteSnapshot, "acquire", add_offline_receipt_fact):
            summary = stager.prepare(job_id, v2_commit_holder["value"], fetch_remote=True)

        self.assertEqual(summary["state"], "failed")
        self.assertTrue(summary["network_attempted"])
        self.assertTrue(summary["last_attempt"]["network_attempted"])
        self.assertTrue(summary["last_failure"]["network_attempted"])
        self.assertIn("synthetic diff failure", summary["last_failure"]["detail"])
        self.assertEqual(service.status(job_id)["package_configured"], len(self.ids))


if __name__ == "__main__":
    unittest.main()
