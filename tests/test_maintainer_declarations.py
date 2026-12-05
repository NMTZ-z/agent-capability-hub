"""Original local fixtures for the narrow declaration mode; no upstream bodies.

These tests check product mechanics, not historical semantic review or real-host
human authentication. Source scripts are inert fixture bytes and never executed.
"""
import asyncio
import copy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ach.maintainer_library import HostDecision, MaintainerLibrary
from ach.maintainer_declarations import acquired_tree_oid
from ach.local_git_source import inspect_files
from ach.maintainer_results import digest, standard_identity, validate_release
from ach.release_session import ReleaseSession
from tests.test_maintainer_library import git, commit
from tests.test_release_session import Host

SCHEMA = "ach.maintainer-declaration/1"


def declaration(repo, ids):
    sha = git(repo, "rev-parse", "HEAD")
    return {
        "schema": SCHEMA, "release_id": "original-fixture-declaration-1",
        "publisher": "Synthetic maintainer", "statement": "Self-reviewed reference, not certification or execution permission.",
        "method": {"version": "primary-guidance-v1", "digest": digest({"scope": "primary guidance only"})},
        "source": {"repository": repo.as_uri(), "commit": sha},
        "standard": standard_identity(),
        "results": [{"id": ident, "type": "skill" if ident.startswith("skills/") else "expert",
                     "source": {"commit": sha, "tree_oid": git(repo, "rev-parse", sha + ":" + ident)},
                     "category": "original", "declaration": {
                         "decision": "maintainer_self_reviewed_reference", "scope": "primary_guidance_entry",
                         "note": "Only the primary guidance entry; no historical per-file pass is claimed."}}
                    for ident in ids],
        "exceptions": [],
    }


class MaintainerDeclarationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.repo = self.base / "original-source"
        self.root = self.base / "separate-data"
        self.repo.mkdir()
        git(self.repo, "init", "--template=")
        for ident, entry in [("skills/demo", "SKILL.md"), ("experts/demo", "PLAYBOOK.md")]:
            p = self.repo / ident
            p.mkdir(parents=True)
            (p / entry).write_text("# Original synthetic guidance\nSummarize supplied text only.\n")
            (p / "other.md").write_text("Reference outside this declaration's reading scope.\n")
            (p / "tool.py").write_text("raise RuntimeError('Never execute source fixture')\n")
        commit(self.repo)
        self.manifest = declaration(self.repo, ["skills/demo", "experts/demo"])
        self.service = MaintainerLibrary(self.root, consent_handler=lambda req: HostDecision(True, "synthetic-choice"))
        guard = patch("socket.socket.connect", side_effect=AssertionError("network forbidden in declaration test"))
        guard.start()
        self.addCleanup(guard.stop)

    def choose(self, manifest=None, service=None, ids=None):
        m = self.manifest if manifest is None else manifest
        return (service or self.service).choose(m, expected_digest=digest(m),
            selected_ids=ids or [i["id"] for i in m["results"] + m["exceptions"]])["job_id"]

    def admit(self):
        job = self.choose()
        self.assertEqual(self.service.resume(job, local_repository=str(self.repo))["admitted"], 2)
        return job

    def test_primary_guidance_only_no_recursive_markdown_or_execution(self):
        self.admit()
        for ident, kind, entry in [("demo", "skill", "SKILL.md"), ("demo", "expert", "PLAYBOOK.md")]:
            value = self.service.read(ident, kind)
            self.assertEqual(set(value["files"]), {entry})
            self.assertIn("Summarize supplied text only", value["body"])
            self.assertNotIn("outside this declaration", value["body"])
            self.assertFalse(value["execution_authorized"])
            self.assertEqual(value["dependency_readiness"], "unverified")

    def test_explicit_host_selection_and_manifest_are_required(self):
        with self.assertRaises(ValueError):
            self.choose(service=MaintainerLibrary(self.root))
        fake = copy.deepcopy(self.manifest)
        fake["accepted"] = True
        with self.assertRaises(ValueError):
            self.choose(fake)
        declined = MaintainerLibrary(self.root, consent_handler=lambda req: HostDecision(False, "declined"))
        job = self.choose(service=declined)
        self.assertEqual(declined.resume(job, local_repository=str(self.repo))["admitted"], 0)
        with self.assertRaises((ValueError, OSError)):
            declined.read("demo", "skill")

    def test_exact_selection_does_not_enable_unselected_asset(self):
        calls = []
        svc = MaintainerLibrary(self.root, consent_handler=lambda req: calls.append(req) or HostDecision(True, "selected-one"))
        job = self.choose(service=svc, ids=["skills/demo"])
        self.assertEqual(calls[0]["manifest"], self.manifest)
        self.assertEqual(calls[0]["manifest_digest"], digest(self.manifest))
        self.assertEqual(svc.resume(job, local_repository=str(self.repo))["admitted"], 1)
        with self.assertRaises((ValueError, OSError)):
            svc.read("demo", "expert")

    def test_fixed_commit_not_working_tree_and_restart_reuse(self):
        job = self.choose()
        (self.repo / "skills/demo/SKILL.md").write_text("Later changed content is not this release.\n")
        commit(self.repo)
        self.assertEqual(self.service.resume(job, local_repository=str(self.repo))["admitted"], 2)
        restarted = MaintainerLibrary(self.root)
        self.assertIn("Summarize supplied text only", restarted.read("demo", "skill")["body"])
        self.assertEqual(restarted.status(job)["admitted"], 2)

    def test_source_tree_mismatch_is_per_item_not_trust_override(self):
        m = copy.deepcopy(self.manifest)
        m["results"][0]["source"]["tree_oid"] = "0" * 40
        job = self.choose(m)
        state = self.service.resume(job, local_repository=str(self.repo))
        self.assertEqual(state["admitted"], 1)
        with self.assertRaises((ValueError, OSError)):
            self.service.read("demo", "skill")
        self.assertIn("Summarize", self.service.read("demo", "expert")["body"])

    def test_tampered_local_readable_bytes_refused(self):
        job = self.admit()
        target = self.service._entry("skills/demo") / "readable/SKILL.md"
        target.write_text("Changed local content must not be silently trusted.\n")
        with self.assertRaises((ValueError, OSError)):
            MaintainerLibrary(self.root).read("demo", "skill")
        self.assertEqual(self.service.status(job)["admitted"], 1)

    def test_content_and_receipt_tampering_cannot_rebind_fixed_manifest_tree(self):
        job = self.admit()
        target = self.service._entry("skills/demo")
        receipt_path = target / "entry.json"
        receipt = json.loads(receipt_path.read_text())
        for branch in ("complete", "readable"):
            (target / branch / "SKILL.md").write_text("Altered bytes with matching mutable receipt.\n")
        receipt["acquisition_inventory"] = inspect_files(target / "complete")[0]
        receipt["readable_inventory"] = inspect_files(target / "readable")[0]
        receipt_path.write_text(json.dumps(receipt))
        restarted = MaintainerLibrary(self.root)
        with self.assertRaises(ValueError):
            restarted.read("demo", "skill")
        status = restarted.status(job)
        self.assertEqual(status["admitted"], 1)
        bad = next(x for x in status["items"] if x["id"] == "skills/demo")
        self.assertEqual(bad["state"], "binding_mismatch")
        self.assertFalse(bad["content_enabled"])

    def test_nested_tree_oid_and_git_directory_sorting_use_real_git_oracle(self):
        package = self.repo / "skills/demo"
        # Git sorts a directory as name + slash, not plain name.
        paths = ["a.c", "a/file.md", "a/deep/z.md", "a0.md", "a/deep.c",
                 "a/deep0", "日本語/説明.md", "z", "exec.sh"]
        for name in paths:
            dest = package / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text("Synthetic bytes for " + name + "\n")
        (package / "exec.sh").chmod(0o755)
        commit(self.repo)
        inventory, contents = inspect_files(package)
        expected = git(self.repo, "rev-parse", "HEAD:skills/demo")
        self.assertEqual(acquired_tree_oid(inventory, contents), expected)
        self.assertEqual(acquired_tree_oid(list(reversed(inventory)), contents), expected)
        changed_mode = copy.deepcopy(inventory)
        next(x for x in changed_mode if x["path"] == "exec.sh")["mode"] = "100644"
        self.assertNotEqual(acquired_tree_oid(changed_mode, contents), expected)
        m = declaration(self.repo, ["skills/demo"])
        job = self.choose(m)
        self.assertEqual(self.service.resume(job, local_repository=str(self.repo))["admitted"], 1)
        self.assertEqual(set(MaintainerLibrary(self.root).read("demo", "skill")["files"]), {"SKILL.md"})

    def test_withdrawal_preserves_data_but_stops_restart_reads(self):
        job = self.admit()
        path = self.service._entry("skills/demo") / "readable/SKILL.md"
        saved = path.read_bytes()
        self.assertTrue(self.service.withdraw(job)["withdrawn"])
        self.assertEqual(path.read_bytes(), saved)
        restarted = MaintainerLibrary(self.root)
        with self.assertRaises((ValueError, OSError)):
            restarted.read("demo", "skill")
        self.assertEqual(restarted.status(job)["admitted"], 0)

    def test_missing_projection_and_scope_never_fall_back_to_original(self):
        m = copy.deepcopy(self.manifest)
        m["results"] = []
        m["exceptions"] = [
            {"id": "skills/demo", "category": "sanitized", "state": "unsupported_scope", "reason": "Existing sanitized artifact not supplied."},
            {"id": "experts/demo", "category": "scope_limited", "state": "unsupported_scope", "reason": "Existing reference subset not supplied."},
        ]
        job = self.choose(m)
        state = self.service.resume(job, local_repository=str(self.repo))
        self.assertEqual(state["admitted"], 0)
        self.assertEqual({x["state"] for x in state["items"]}, {"unsupported_scope"})
        for kind in ("skill", "expert"):
            with self.assertRaises((ValueError, OSError)):
                self.service.read("demo", kind)

    def test_hold_skip_cannot_be_declared_enabled(self):
        for category in ("sanitized", "scope_limited", "hold", "skip"):
            m = copy.deepcopy(self.manifest)
            m["results"][0]["category"] = category
            with self.subTest(category=category), self.assertRaises(ValueError):
                validate_release(m)
        for category in ("hold", "skip"):
            m = copy.deepcopy(self.manifest)
            m["exceptions"] = [{"id": "skills/exception", "category": category,
                                "state": "unsupported_scope", "reason": "Must stay excluded."}]
            with self.subTest(category=category), self.assertRaises(ValueError):
                validate_release(m)

    def test_asset_traversal_duplicate_and_scope_expansion_rejected(self):
        for ident in ("skills/../demo", "skills/../../escape", "/skills/demo", "skills/.."):
            m = copy.deepcopy(self.manifest)
            m["results"][0]["id"] = ident
            with self.subTest(ident=ident), self.assertRaises(ValueError):
                validate_release(m)
        m = copy.deepcopy(self.manifest)
        m["results"].append(copy.deepcopy(m["results"][0]))
        with self.assertRaises(ValueError):
            validate_release(m)
        m = copy.deepcopy(self.manifest)
        m["results"][0]["declaration"]["scope"] = "all_recursive_files"
        with self.assertRaises(ValueError):
            validate_release(m)

    def test_no_main_entry_reports_product_limit_not_fake_admission(self):
        (self.repo / "skills/demo/SKILL.md").unlink()
        commit(self.repo)
        m = declaration(self.repo, ["skills/demo"])
        job = self.choose(m)
        state = self.service.resume(job, local_repository=str(self.repo))
        self.assertEqual(state["admitted"], 0)
        self.assertFalse(state["items"][0]["content_enabled"])
        self.assertTrue(state["items"][0].get("reason"))

    def test_session_elicitation_declared_scope_confirm_read_and_withdraw(self):
        path = self.base / "declaration.json"
        path.write_text(json.dumps(self.manifest))
        product = ReleaseSession(self.root, [path])
        host = Host()
        key = digest(self.manifest)
        rows = product.items(key, 0, 1)
        self.assertEqual(rows["next_offset"], 1)
        preview = product.preview(host, key, scope="selected", selected_ids=["skills/demo"])
        self.assertFalse(self.root.exists())
        result = asyncio.run(product.confirm(host, preview["preview_id"]))
        self.assertEqual(result["status"], "choice_recorded")
        self.assertFalse(result["human_identity_verified"])
        display = json.loads(host.calls[0][0].split("\n", 1)[1])
        self.assertEqual(display["manifest_digest"], key)
        self.assertEqual(display["selected_ids"], ["skills/demo"])
        self.assertEqual(display["source"], self.manifest["source"])
        self.assertTrue(display["not_certification"])
        self.assertEqual(product.library.resume(key, local_repository=str(self.repo))["admitted"], 1)
        self.assertEqual(set(product.library.read("demo", "skill")["files"]), {"SKILL.md"})
        withdrawn = product.preview(host, key, operation="withdraw")
        result = asyncio.run(product.confirm(host, withdrawn["preview_id"]))
        self.assertEqual(result["status"], "choice_recorded")
        self.assertEqual(MaintainerLibrary(self.root).status(key)["admitted"], 0)

    def test_session_no_elicitation_support_has_no_consent_fallback(self):
        path = self.base / "declaration.json"
        path.write_text(json.dumps(self.manifest))
        product = ReleaseSession(self.root, [path])
        host = Host(support=False)
        preview = product.preview(host, digest(self.manifest))
        result = asyncio.run(product.confirm(host, preview["preview_id"]))
        self.assertEqual(result["status"], "confirmation_unavailable")
        self.assertFalse(self.root.exists())
        self.assertEqual(host.calls, [])

    def test_expert_named_entry_uses_existing_selector_not_all_agent_files(self):
        expert = self.repo / "experts/demo"
        (expert / "PLAYBOOK.md").unlink()
        (expert / "agents").mkdir()
        (expert / "agents/lead.md").write_text("Named primary guidance only.\n")
        (expert / "agents/other.md").write_text("Non-selected collaborator guide.\n")
        (expert / "plugin.json").write_text(json.dumps({"agentName": "lead", "agents": "agents"}))
        commit(self.repo)
        m = declaration(self.repo, ["experts/demo"])
        job = self.choose(m)
        self.assertEqual(self.service.resume(job, local_repository=str(self.repo))["admitted"], 1)
        value = self.service.read("demo", "expert")
        self.assertEqual(set(value["files"]), {"agents/lead.md"})
        self.assertNotIn("Non-selected collaborator", value["body"])

    def test_discovery_accepts_declaration_without_fabricated_old_evidence(self):
        path = self.base / "declaration.json"
        path.write_text(json.dumps(self.manifest))
        session = ReleaseSession(self.root, [path])
        releases = session.list_releases()["releases"]
        self.assertEqual(releases[0]["manifest_digest"], digest(self.manifest))
        rows = session.items(digest(self.manifest))["items"]
        self.assertEqual(len(rows), 2)
        self.assertFalse(self.root.exists())
        serialized = json.dumps(self.manifest)
        self.assertNotIn("record_digest", serialized)
        self.assertNotIn("coverage_evidence_digest", serialized)


if __name__ == "__main__":
    unittest.main()
