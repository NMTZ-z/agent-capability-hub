"""Synthetic central version switching; no real sources or hosts."""
from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import unittest
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

from ach.capability_resources import capability_binding, read_resource
from ach.feedback import record_usage_report
from ach.maintainer_library import HostDecision
from ach.maintainer_results import digest
from ach.planning import resolve_task_response
from ach.release_session import ReleaseSession
from ach.review_catalog import build_review_release
from ach.review_choice_library import ReviewChoiceLibrary
from ach.source_updates import ReviewChoiceSourceUpdates
from tests.test_maintainer_library import commit, git
from tests.test_review_catalog import minimal_catalog


class Host:
    client_capabilities = {"elicitation": {"form": {}}}

    def __init__(self, *, accept=True):
        self.accept = accept
        self.calls = []

    async def elicit_form(self, *, message, requested_schema):
        self.calls.append((message, copy.deepcopy(requested_schema)))
        binding = requested_schema["properties"]["choice_binding"]["default"]
        return {"action": "accept", "content": {"confirm": self.accept,
                                                     "choice_binding": binding}}


class CapabilityVersionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ach-central-version-", dir="/private/tmp")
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
            (package / guide).write_text(
                "---\nversion: 1.0.0\ndescription: synthetic capacity report\n---\n"
                "# Capacity report\nInput bytes: 2147483648\nOutput: 2 GB.\n",
                encoding="utf-8")
        self.v1_commit = commit(self.repo)
        self.catalog["source"] = {"repository": self.repo.as_uri(), "commit": self.v1_commit}
        for item in self.catalog["items"]:
            item["review_version"] = self.v1_commit
        self.manifest = build_review_release(
            self.catalog, release_id="capacity-v1", publisher="Fixture",
            statement="Synthetic V1 review",
        )
        self.root = self.base / "data"
        self.library = ReviewChoiceLibrary(
            self.root, consent_handler=lambda _: HostDecision(True, "fixture-v1"),
        )
        self.item_id = self.ids[0]
        self.capability_id = self.item_id.split("/", 1)[1]
        self.job_id = self.library.choose(
            self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids,
        )["job_id"]
        self.library.resume(self.job_id, local_repository=self.repo)

    def make_v2(self):
        guide = self.repo / self.item_id / "SKILL.md"
        guide.write_text(
            "---\nversion: 1.0.0\ndescription: synthetic capacity report\n---\n"
            "# Capacity report\nInput bytes: 2147483648\nOutput: 2 GiB.\n",
            encoding="utf-8")
        return commit(self.repo)

    def prepare_v2(self):
        return ReviewChoiceSourceUpdates(self.library).prepare(
            self.job_id, self.make_v2(), local_repository=self.repo)

    def confirm_version(self, host, update_id, target_version_id, operation="activate"):
        session = ReleaseSession(self.root)
        preview = session.preview_capability_version_change(
            host, update_id, self.capability_id, "skill", target_version_id, operation=operation)
        self.assertEqual(preview["status"], "confirmation_required")
        return asyncio.run(session.confirm(host, preview["preview_id"]))

    def test_confirmed_v2_switch_keeps_old_binding_readable_and_rollback_restores_v1(self):
        v1 = self.library.read(self.capability_id, "skill")
        v1_binding = capability_binding(v1)
        v2_commit = self.make_v2()
        update = ReviewChoiceSourceUpdates(self.library).prepare(
            self.job_id, v2_commit, local_repository=self.repo)

        # Preparation and acquisition must never switch the central pointer.
        self.assertEqual(update["state"], "prepared")
        self.assertIn("2 GB", self.library.read(self.capability_id, "skill")["body"])

        result = self.confirm_version(Host(), update["update_id"], update["update_id"])
        self.assertEqual(result["status"], "choice_recorded")
        current = self.library.read(self.capability_id, "skill")
        self.assertIn("2 GiB", current["body"])
        self.assertEqual(current["version"], v1["version"])
        self.assertNotEqual(capability_binding(current)["manifest_digest"], v1_binding["manifest_digest"])

        old_file = read_resource(
            self.root, self.capability_id, "skill", v1_binding, path="SKILL.md")
        self.assertIn("2 GB", old_file["body"])

        versions = self.library.versions(self.capability_id, "skill")
        self.assertEqual({item["version_id"] for item in versions["versions"]},
                         {self.job_id, update["update_id"]})
        self.assertNotEqual(v1["catalog_source_metadata"]["source_commit"], current["source_commit"])
        self.assertEqual(v1["version"], current["version"])
        self.assertFalse(next(item for item in versions["versions"]
                              if item["version_id"] == update["update_id"])["old_review_inherited"])

        rolled_back = self.confirm_version(
            Host(), update["update_id"], self.job_id, operation="rollback")
        self.assertEqual(rolled_back["status"], "choice_recorded")
        self.assertIn("2 GB", self.library.read(self.capability_id, "skill")["body"])
        self.assertTrue((self.library.base / "versions" / update["update_id"]
                         / "entries" / self.item_id).exists())

    def _resolve_and_read(self):
        response = resolve_task_response(self.root, "create a capacity report")
        self.assertTrue(response["selected"], response["missing"])
        selected = next((item for item in response["selected"]
                         if item["id"] == self.capability_id and item["type"] == "skill"), None)
        self.assertIsNotNone(selected, response["selected"])
        next_call = selected["next_call"]
        self.assertEqual(next_call["tool"], "read_capability_resource")
        arguments = next_call["arguments"]
        value = read_resource(self.root, arguments["capability_id"],
                              arguments["capability_type"], arguments["read_binding"])
        return response, selected, value

    def test_resolve_next_call_reads_v2_pinned_v1_and_rolled_back_v1(self):
        _, v1_selected, v1_read = self._resolve_and_read()
        v1_binding = v1_selected["read_binding"]
        self.assertEqual(v1_binding["manifest_digest"], self.job_id)
        self.assertIn("2 GB", v1_read["body"])

        update = self.prepare_v2()
        self.confirm_version(Host(), update["update_id"], update["update_id"])
        _, v2_selected, v2_read = self._resolve_and_read()
        self.assertEqual(v2_selected["read_binding"]["manifest_digest"], update["update_id"])
        self.assertEqual(v2_selected["trust_level"], "user_selected_unreviewed")
        self.assertIn("unreviewed", v2_selected["trust_basis"])
        self.assertNotIn("user-selected maintainer result", v2_selected["trust_basis"])
        self.assertIn("2 GiB", v2_read["body"])

        # A task already bound to V1 continues to read that fixed package.
        pinned = read_resource(self.root, self.capability_id, "skill", v1_binding)
        self.assertIn("2 GB", pinned["body"])

        self.confirm_version(Host(), update["update_id"], self.job_id, operation="rollback")
        _, rolled_back, v1_after_rollback = self._resolve_and_read()
        self.assertEqual(rolled_back["read_binding"]["manifest_digest"], self.job_id)
        self.assertIn("2 GB", v1_after_rollback["body"])

    def test_active_v2_beats_same_id_formal_library_for_resolve_and_card(self):
        update = self.prepare_v2()
        self.confirm_version(Host(), update["update_id"], update["update_id"])
        formal = self.root / "library" / "skills" / self.capability_id
        formal.mkdir(parents=True)
        (formal / "manifest.toml").write_text(
            '\n'.join([
                f'id = "{self.capability_id}"',
                'type = "skill"',
                'name = "formal collision"',
                'description = "synthetic capacity report"',
                'tags = ["capacity", "report"]',
                'body = "BODY.md"',
                'trust_level = "reviewed"',
                '',
                '[compatibility]',
                'read_only_mcp = true',
                'read_only_mcp_scope = "universal"',
            ]) + '\n', encoding="utf-8")
        (formal / "BODY.md").write_text("formal collision body\n", encoding="utf-8")

        _, selected, value = self._resolve_and_read()
        self.assertEqual(selected["read_binding"]["manifest_digest"], update["update_id"])
        self.assertIn("2 GiB", value["body"])

        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules

        modules = fake_mcp_modules()
        with patch.dict(sys.modules, dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), modules))):
            server = create_server(self.root)
        card = server.tools["get_capability_card"](self.capability_id, "skill")
        self.assertEqual(card["next_call"]["arguments"]["read_binding"]["manifest_digest"], update["update_id"])
        self.assertEqual(card["review_status"], "unreviewed")
        audit = server.tools["get_capability_card"](self.capability_id, "skill", detail="full")
        self.assertEqual(audit["manifest_digest"], update["update_id"])
        self.assertEqual(card["trust_level"], "user_selected_unreviewed")
        untyped_card = server.tools["get_capability_card"](self.capability_id)
        self.assertEqual(untyped_card, card)

        shutil.rmtree(formal)
        formal_expert = self.root / "library" / "experts" / self.capability_id
        formal_expert.mkdir(parents=True)
        (formal_expert / "manifest.toml").write_text(
            '\n'.join([
                f'id = "{self.capability_id}"',
                'type = "expert"',
                'name = "same id expert"',
                'description = "synthetic capacity report"',
                'tags = ["capacity", "report"]',
                'body = "BODY.md"',
                'trust_level = "reviewed"',
            ]) + '\n', encoding="utf-8")
        (formal_expert / "BODY.md").write_text("same id expert body\n", encoding="utf-8")
        modules = fake_mcp_modules()
        with patch.dict(sys.modules, dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), modules))):
            expert_only_server = create_server(self.root)
        from ach.registry.store import AmbiguousCapabilityError
        with self.assertRaises(AmbiguousCapabilityError):
            expert_only_server.tools["get_capability_card"](self.capability_id)

    def test_v2_body_terms_do_not_create_purpose_matches(self):
        guide = self.repo / self.item_id / "SKILL.md"
        guide.write_text(
            "---\nversion: 1.0.0\ndescription: synthetic capacity report\n---\n"
            "# Capacity report\nbanana moonstone foobar quartz clementine.\n",
            encoding="utf-8")
        update = ReviewChoiceSourceUpdates(self.library).prepare(
            self.job_id, commit(self.repo), local_repository=self.repo)
        self.confirm_version(Host(), update["update_id"], update["update_id"])

        # Keep this test focused on match inputs. The confirmed V2 snapshot is
        # still unreviewed in its real library record; the temporary trust
        # override makes it eligible so body leakage cannot be masked by the
        # separate Resolver trust gate.
        capability = ReviewChoiceLibrary._capability(self.library.read(self.capability_id, "skill"))
        self.assertEqual(capability.trust_level, "user_selected_unreviewed")
        self.assertIn("banana moonstone foobar quartz clementine", capability.body)
        candidate = replace(
            capability, trust_level="reviewed",
            source_metadata={**capability.source_metadata,
                             "admission_kind": "review_choice_version_v1"},
        )
        import ach.planning as planning
        from ach.resolver import resolve_task as resolve_capability_plan

        def capture_match_inputs(task_text, capabilities, **kwargs):
            capabilities = list(capabilities)
            v2 = next(item for item in capabilities
                      if item.source_metadata.get("admission_kind") == "review_choice_version_v1")
            self.assertEqual(v2.body, "")
            return resolve_capability_plan(task_text, capabilities, **kwargs)

        with (patch.object(ReviewChoiceLibrary, "capabilities", return_value=[candidate]),
              patch.object(planning, "resolve_capability_plan", side_effect=capture_match_inputs)):
            response = resolve_task_response(self.root, "banana moonstone foobar quartz clementine")
        self.assertEqual(response["selected"], [])

    def test_withdrawing_v1_blocks_derived_v2_read_search_preview_and_feedback(self):
        update = self.prepare_v2()
        self.confirm_version(Host(), update["update_id"], update["update_id"])
        binding = capability_binding(self.library.read(self.capability_id, "skill"))
        self.assertEqual(binding["manifest_digest"], update["update_id"])

        withdrawn = self.library.withdraw(self.job_id)
        self.assertTrue(withdrawn["withdrawn"])
        retained = (self.library.base / "versions" / update["update_id"] / "entries"
                    / self.item_id / "complete" / "SKILL.md")
        self.assertTrue(retained.is_file())
        history = self.library._read_json(self.library._job(self.job_id) / "trust.json")
        self.assertEqual(history["events"][-1]["kind"], "withdraw")

        with self.assertRaisesRegex(ValueError, "withdrawn"):
            read_resource(self.root, self.capability_id, "skill", binding, path="SKILL.md")
        self.assertNotIn(self.capability_id, [item.id for item in self.library.capabilities()])
        self.assertEqual(self.library.search("capacity report"), [])

        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules

        modules = fake_mcp_modules()
        with patch.dict(sys.modules, dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), modules))):
            server = create_server(self.root)
        self.assertNotIn(self.capability_id,
                         [item["id"] for item in server.tools["search_capabilities"]("capacity report")["items"]])

        with self.assertRaisesRegex(ValueError, "withdrawn"):
            self.library.preview_version_change(
                self.item_id, self.job_id, operation="rollback", update_id=update["update_id"])
        with self.assertRaises((OSError, ValueError)):
            record_usage_report(
                self.root, capability_id=self.capability_id, capability_type="skill", agent="codex",
                usage_mode="pilot", outcome="success", read_binding=binding,
                artifact_verification="yes", evidence_ref="output/capacity.txt", event_id="withdrawn-v2-use")

    def test_candidate_parent_directory_sync_failure_prevents_success_receipt(self):
        first = self.prepare_v2()
        from ach import reviewed_library

        target_parent = self.library._version_entry(first["update_id"], self.item_id).parent
        synced = []
        original_sync = reviewed_library._fsync_directory

        def fail_target_parent(path):
            path = Path(path)
            synced.append(path)
            if path == target_parent:
                raise OSError("injected version parent fsync failure")
            return original_sync(path)

        session = ReleaseSession(self.root)
        host = Host()
        preview = session.preview_capability_version_change(
            host, first["update_id"], self.capability_id, "skill", first["update_id"])
        with patch.object(reviewed_library, "_fsync_directory", side_effect=fail_target_parent):
            failed = asyncio.run(session.confirm(host, preview["preview_id"]))
        self.assertEqual(failed["status"], "version_change_failed")
        self.assertFalse(failed["changed"])
        self.assertEqual(failed["active_version_id"], self.job_id)
        self.assertIn(target_parent, synced)
        self.assertIn("2 GB", self.library.read(self.capability_id, "skill")["body"])

        guide = self.repo / self.item_id / "SKILL.md"
        guide.write_text(
            "---\nversion: 1.0.0\ndescription: synthetic capacity report\n---\n"
            "# Capacity report\nInput bytes: 3221225472\nOutput: 3 GiB.\n",
            encoding="utf-8")
        second = ReviewChoiceSourceUpdates(self.library).prepare(
            self.job_id, commit(self.repo), local_repository=self.repo)
        target_parent = self.library._version_entry(second["update_id"], self.item_id).parent

        recorded = []

        def record_sync(path):
            recorded.append(Path(path))
            return original_sync(Path(path))

        retry = session.preview_capability_version_change(
            host, second["update_id"], self.capability_id, "skill", second["update_id"])
        with patch.object(reviewed_library, "_fsync_directory", side_effect=record_sync):
            succeeded = asyncio.run(session.confirm(host, retry["preview_id"]))
        self.assertEqual(succeeded["status"], "choice_recorded")
        active_parent = self.library.base
        self.assertIn(target_parent, recorded)
        self.assertIn(self.library.base / "staging", recorded)
        self.assertIn(target_parent.parent, recorded)
        self.assertIn(target_parent.parent.parent, recorded)
        self.assertEqual(recorded[-1], active_parent)

    def test_existing_candidate_reconfirmation_syncs_tree_and_ancestors(self):
        update = self.prepare_v2()
        from ach import reviewed_library

        target = self.library._version_entry(update["update_id"], self.item_id)
        target_parent = target.parent
        original_sync = reviewed_library._fsync_directory
        fail_once = True

        def fail_first_target_parent_sync(path):
            nonlocal fail_once
            path = Path(path)
            if path == target_parent and fail_once:
                fail_once = False
                raise OSError("injected first candidate parent fsync failure")
            return original_sync(path)

        session, host = ReleaseSession(self.root), Host()
        preview = session.preview_capability_version_change(
            host, update["update_id"], self.capability_id, "skill", update["update_id"])
        with patch.object(reviewed_library, "_fsync_directory", side_effect=fail_first_target_parent_sync):
            failed = asyncio.run(session.confirm(host, preview["preview_id"]))
        self.assertEqual(failed["status"], "version_change_failed")
        self.assertFalse(failed["changed"])
        self.assertEqual(failed["active_version_id"], self.job_id)
        self.assertTrue((target / "entry.json").is_file())

        retry = session.preview_capability_version_change(
            host, update["update_id"], self.capability_id, "skill", update["update_id"])
        recorded = []

        def record_sync(path):
            path = Path(path)
            recorded.append(path)
            return original_sync(path)

        with patch.object(reviewed_library, "_fsync_directory", side_effect=record_sync):
            succeeded = asyncio.run(session.confirm(host, retry["preview_id"]))
        self.assertEqual(succeeded["status"], "choice_recorded")
        ancestors = [target_parent, target_parent.parent, target_parent.parent.parent,
                     target_parent.parent.parent.parent, self.library.base]
        for ancestor in ancestors:
            self.assertIn(ancestor, recorded)
        positions = [recorded.index(ancestor) for ancestor in ancestors]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(recorded[-1], self.library.base)
        self.assertEqual(self.library._current_version(self.item_id), update["update_id"])

    def test_active_parent_fsync_failure_reports_visible_pointer_for_requery(self):
        update = self.prepare_v2()
        from ach import reviewed_library

        original_sync = reviewed_library._fsync_directory
        active_parent = self.library.base

        def fail_active_parent(path):
            path = Path(path)
            if (path == active_parent
                    and self.library._current_version(self.item_id) == update["update_id"]):
                raise OSError("injected active map parent fsync failure")
            return original_sync(path)

        session = ReleaseSession(self.root)
        host = Host()
        preview = session.preview_capability_version_change(
            host, update["update_id"], self.capability_id, "skill", update["update_id"])
        with patch.object(reviewed_library, "_fsync_directory", side_effect=fail_active_parent):
            result = asyncio.run(session.confirm(host, preview["preview_id"]))

        self.assertEqual(result["status"], "version_change_state_uncertain")
        self.assertTrue(result["changed"])
        self.assertEqual(result["active_version_id"], update["update_id"])
        self.assertFalse(result["active_pointer_durability_confirmed"])
        self.assertIn("get_capability_versions", result["next_step"])
        self.assertEqual(self.library._current_version(self.item_id), update["update_id"])
        self.assertIn("2 GiB", self.library.read(self.capability_id, "skill")["body"])

    def test_declined_confirmation_and_cross_item_rollback_leave_the_active_version_unchanged(self):
        update = self.prepare_v2()
        before = self.library.read(self.capability_id, "skill")
        declined = self.confirm_version(Host(accept=False), update["update_id"], update["update_id"])
        self.assertEqual(declined["status"], "confirmation_declined")
        self.assertEqual(capability_binding(self.library.read(self.capability_id, "skill")),
                         capability_binding(before))
        with self.assertRaises((OSError, ValueError)):
            self.library.preview_version_change(
                "experts/fixture-1", self.job_id, operation="rollback", update_id=update["update_id"])

    def test_wrong_source_and_cross_typed_version_bindings_are_rejected(self):
        update = self.prepare_v2()
        record_path = (self.library.base / "source-updates" / update["update_id"] / "record.json")
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record["source"]["repository"] = "file:///different/source"
        record_path.write_text(json.dumps(record), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "source"):
            ReviewChoiceSourceUpdates(self.library).candidate(
                update["update_id"], self.item_id, require_v1_choice=True)

        # Restore the update record, then admit a version and corrupt its typed ID.
        guide = self.repo / self.item_id / "SKILL.md"
        guide.write_text(
            "---\nversion: 1.0.0\ndescription: synthetic capacity report\n---\n"
            "# Capacity report\nInput bytes: 2147483648\nOutput: 2048 MiB.\n",
            encoding="utf-8")
        valid = ReviewChoiceSourceUpdates(self.library).prepare(
            self.job_id, commit(self.repo), local_repository=self.repo)
        self.confirm_version(Host(), valid["update_id"], valid["update_id"])
        with self.assertRaises((OSError, ValueError)):
            self.library.read(self.capability_id, "expert", manifest_digest=valid["update_id"])
        target = self.library._version_entry(valid["update_id"], self.item_id) / "entry.json"
        receipt = json.loads(target.read_text(encoding="utf-8"))
        receipt["item_id"] = "experts/fixture-1"
        target.write_text(json.dumps(receipt), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "receipt mismatch"):
            self.library.read(self.capability_id, "skill")

    def test_v2_is_unreviewed_and_tampered_bytes_fail_closed(self):
        update = self.prepare_v2()
        self.confirm_version(Host(), update["update_id"], update["update_id"])
        value = self.library.read(self.capability_id, "skill")
        capability = ReviewChoiceLibrary._capability(value)
        self.assertEqual(capability.trust_level, "user_selected_unreviewed")
        self.assertEqual(capability.source_metadata["version_review_status"], "unreviewed")
        self.assertFalse(capability.source_metadata["old_review_inherited"])
        self.assertNotIn("review", capability.source_metadata)
        retained = (self.library.base / "versions" / update["update_id"] / "entries"
                    / self.item_id / "complete" / "SKILL.md")
        retained.write_text("tampered bytes", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.library.read(self.capability_id, "skill")
        versions = self.library.versions(self.capability_id, "skill")["versions"]
        v2 = next(item for item in versions if item["version_id"] == update["update_id"])
        self.assertFalse(v2["available"])
        self.assertTrue(v2["active"])

    def test_withdrawn_v1_cannot_authorize_a_first_v2_switch(self):
        update = self.prepare_v2()
        self.library.withdraw(self.job_id)
        session = ReleaseSession(self.root)
        with self.assertRaisesRegex(ValueError, "withdrawn"):
            session.preview_capability_version_change(
                Host(), update["update_id"], self.capability_id, "skill", update["update_id"])

    def test_failed_atomic_pointer_replace_keeps_v2_active_and_candidate_reusable(self):
        first = self.prepare_v2()
        self.confirm_version(Host(), first["update_id"], first["update_id"])
        self.assertIn("2 GiB", self.library.read(self.capability_id, "skill")["body"])
        guide = self.repo / self.item_id / "SKILL.md"
        guide.write_text(
            "---\nversion: 1.0.0\ndescription: synthetic capacity report\n---\n"
            "# Capacity report\nInput bytes: 3221225472\nOutput: 3 GiB.\n",
            encoding="utf-8")
        third_commit = commit(self.repo)
        third = ReviewChoiceSourceUpdates(self.library).prepare(
            self.job_id, third_commit, local_repository=self.repo)
        session = ReleaseSession(self.root)
        host = Host()
        preview = session.preview_capability_version_change(
            host, third["update_id"], self.capability_id, "skill", third["update_id"])
        import ach.reviewed_library as reviewed_library
        replace = reviewed_library.os.replace

        def fail_active(source, target):
            if Path(target).name == "active.json":
                raise OSError("injected active map replacement failure")
            return replace(source, target)

        with patch.object(reviewed_library.os, "replace", side_effect=fail_active):
            failed = asyncio.run(session.confirm(host, preview["preview_id"]))
        self.assertEqual(failed["status"], "version_change_failed")
        self.assertIn("injected", failed["reason"])
        self.assertIn("2 GiB", self.library.read(self.capability_id, "skill")["body"])
        saved = self.library.versions(self.capability_id, "skill")["versions"]
        self.assertTrue(next(item for item in saved if item["version_id"] == third["update_id"])["available"])
        self.assertFalse(next(item for item in saved if item["version_id"] == third["update_id"])["active"])

        retry = session.preview_capability_version_change(
            host, third["update_id"], self.capability_id, "skill", third["update_id"])
        succeeded = asyncio.run(session.confirm(host, retry["preview_id"]))
        self.assertEqual(succeeded["status"], "choice_recorded")
        self.assertIn("3 GiB", self.library.read(self.capability_id, "skill")["body"])

    def test_query_rejects_a_snapshot_when_a_confirmed_switch_finishes_mid_query(self):
        update = self.prepare_v2()
        self.confirm_version(Host(), update["update_id"], update["update_id"])
        entered, resume = Event(), Event()
        original = ReviewChoiceLibrary._finish_query

        def pause_after_snapshot(library, context):
            entered.set()
            if not resume.wait(10):
                raise TimeoutError("synthetic query was not resumed")
            return original(library, context)

        with patch.object(ReviewChoiceLibrary, "_finish_query", pause_after_snapshot):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.library.capabilities)
                self.assertTrue(entered.wait(10))
                self.confirm_version(Host(), update["update_id"], self.job_id, operation="rollback")
                resume.set()
                with self.assertRaisesRegex(ValueError, "active capability versions changed"):
                    pending.result(timeout=20)

    def test_version_list_rejects_a_pointer_change_during_its_snapshot(self):
        update = self.prepare_v2()
        self.confirm_version(Host(), update["update_id"], update["update_id"])
        entered, resume = Event(), Event()
        original = ReviewChoiceLibrary._verify_version

        def pause_version_read(library, version_id, item_id):
            result = original(library, version_id, item_id)
            if not entered.is_set():
                entered.set()
                if not resume.wait(10):
                    raise TimeoutError("synthetic version query was not resumed")
            return result

        with patch.object(ReviewChoiceLibrary, "_verify_version", pause_version_read):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.library.versions, self.capability_id, "skill")
                self.assertTrue(entered.wait(10))
                self.confirm_version(Host(), update["update_id"], self.job_id, operation="rollback")
                resume.set()
                with self.assertRaisesRegex(ValueError, "active capability versions changed"):
                    pending.result(timeout=20)

    def test_usage_report_uses_old_read_binding_and_retry_remains_idempotent(self):
        v1_binding = capability_binding(self.library.read(self.capability_id, "skill"))
        update = self.prepare_v2()
        self.confirm_version(Host(), update["update_id"], update["update_id"])
        args = {"capability_id": self.capability_id, "capability_type": "skill", "agent": "codex",
                "usage_mode": "pilot", "outcome": "success", "read_binding": v1_binding,
                "artifact_verification": "yes", "evidence_ref": "output/capacity.txt", "event_id": "v1-use"}
        original = record_usage_report(self.root, **args)
        self.assertTrue(original["changed"])
        self.assertEqual(original["capability"]["version"], v1_binding["version"])
        self.assertEqual(original["capability"]["source_id"], v1_binding["manifest_digest"])
        retry = record_usage_report(self.root, **args)
        self.assertEqual(retry["status"], "duplicate")
        self.assertEqual(retry["capability"], original["capability"])
        v2_binding = capability_binding(self.library.read(self.capability_id, "skill"))
        v2_args = {**args, "read_binding": v2_binding, "event_id": "v2-use"}
        v2_report = record_usage_report(self.root, **v2_args)
        self.assertTrue(v2_report["changed"])
        self.assertEqual(v2_report["capability"]["source_id"], v2_binding["manifest_digest"])

    def test_v1_functional_catalog_stays_bound_to_v1_after_v2_is_active(self):
        update = self.prepare_v2()
        self.confirm_version(Host(), update["update_id"], update["update_id"])
        release_path = self.base / "v1-release.json"
        release_path.write_text(json.dumps(self.manifest), encoding="utf-8")
        catalog = ReleaseSession(self.root, [release_path]).functional_catalog(self.job_id)
        selected = next(item for item in catalog["items"] if item["id"] == self.capability_id)
        self.assertEqual(selected["catalog_status"], "acquired")
        self.assertEqual(selected["source_metadata"]["source_commit"], self.v1_commit)
        self.assertEqual(selected["source_metadata"]["review_version"], self.v1_commit)
        self.assertEqual(catalog["manifest_digest"], self.job_id)

    def test_stale_confirmation_is_rejected_after_another_version_becomes_active(self):
        second = self.prepare_v2()
        self.confirm_version(Host(), second["update_id"], second["update_id"])
        guide = self.repo / self.item_id / "SKILL.md"
        guide.write_text(
            "---\nversion: 1.0.0\ndescription: synthetic capacity report\n---\n"
            "# Capacity report\nInput bytes: 3221225472\nOutput: 3 GiB.\n",
            encoding="utf-8")
        third = ReviewChoiceSourceUpdates(self.library).prepare(
            self.job_id, commit(self.repo), local_repository=self.repo)
        session, stale_host = ReleaseSession(self.root), Host()
        stale = session.preview_capability_version_change(
            stale_host, second["update_id"], self.capability_id, "skill", self.job_id,
            operation="rollback")
        self.confirm_version(Host(), third["update_id"], third["update_id"])
        result = asyncio.run(session.confirm(stale_host, stale["preview_id"]))
        self.assertEqual(result["status"], "preview_stale")
        self.assertIn("3 GiB", self.library.read(self.capability_id, "skill")["body"])

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK not installed")
    def test_installed_stdio_exposes_version_query_switch_fixed_read_and_rollback(self):
        from mcp import ClientSession, StdioServerParameters, types
        from mcp.client.stdio import stdio_client

        prompts = []

        async def elicitation(context, params):
            display = json.loads(params.message.split("\n", 1)[1])
            prompts.append(display)
            self.assertEqual(display["item_id"], self.item_id)
            self.assertFalse(display["execution_authorized"])
            return types.ElicitResult(action="accept", content={
                "confirm": True,
                "choice_binding": params.requestedSchema["properties"]["choice_binding"]["default"]})

        async def call(session, name, arguments=None):
            result = await session.call_tool(name, arguments or {})
            wire = result.model_dump(by_alias=True)
            self.assertFalse(wire.get("isError"), str(result))
            value = wire.get("structuredContent")
            if value is not None:
                return value["result"] if set(value) == {"result"} else value
            return json.loads(next(block.text for block in result.content if getattr(block, "text", None)))

        env = {key: value for key, value in os.environ.items()
               if key not in {"PYTHONHOME", "PYTHONPATH"}}
        parameters = StdioServerParameters(command=sys.executable, args=[
            "-I", "-m", "ach", "--root", str(self.root), "serve", "--transport", "stdio"], env=env)
        v1_binding = capability_binding(self.library.read(self.capability_id, "skill"))
        v2_commit = self.make_v2()

        async def journey():
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write, elicitation_callback=elicitation) as session:
                    await session.initialize()
                    update = await call(session, "prepare_source_update", {
                        "job_id": self.job_id, "v2_commit": v2_commit,
                        "local_repository": str(self.repo), "fetch_remote": False})
                    self.assertEqual(update["state"], "prepared")
                    self.assertIn("2 GB", (await call(session, "inspect_skill", {
                        "skill_id": self.capability_id}))["body"])
                    preview = await call(session, "preview_capability_version_change", {
                        "update_id": update["update_id"], "capability_id": self.capability_id,
                        "capability_type": "skill", "target_version_id": update["update_id"]})
                    switched = await call(session, "confirm_capability_version_change", {
                        "preview_id": preview["preview_id"]})
                    self.assertEqual(switched["status"], "choice_recorded")
                    versions = await call(session, "get_capability_versions", {
                        "capability_id": self.capability_id, "capability_type": "skill"})
                    self.assertEqual(versions["active_version_id"], update["update_id"])
                    current = await call(session, "inspect_skill", {"skill_id": self.capability_id})
                    self.assertIn("2 GiB", current["body"])
                    old = await call(session, "read_capability_resource", {
                        "capability_id": self.capability_id, "capability_type": "skill",
                        "read_binding": v1_binding, "path": "SKILL.md"})
                    self.assertIn("2 GB", old["body"])
                    rollback = await call(session, "preview_capability_version_change", {
                        "update_id": update["update_id"], "capability_id": self.capability_id,
                        "capability_type": "skill", "target_version_id": self.job_id,
                        "operation": "rollback"})
                    result = await call(session, "confirm_capability_version_change", {
                        "preview_id": rollback["preview_id"]})
                    self.assertEqual(result["status"], "choice_recorded")
                    self.assertIn("2 GB", (await call(session, "inspect_skill", {
                        "skill_id": self.capability_id}))["body"])

            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write, elicitation_callback=elicitation) as session:
                    await session.initialize()
                    versions = await call(session, "get_capability_versions", {
                        "capability_id": self.capability_id, "capability_type": "skill"})
                    self.assertEqual(versions["active_version_id"], self.job_id)
            self.assertEqual([item["operation"] for item in prompts], ["activate", "rollback"])

        asyncio.run(journey())
