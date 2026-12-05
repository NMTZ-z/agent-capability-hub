"""Original synthetic local repositories only; simulated host consent, no network."""
import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from ach.local_git_source import LocalGitSnapshot, inspect_files, read_regular, relative_path, write_once
from ach.maintainer_library import HostDecision, MaintainerLibrary
from ach.maintainer_results import bind_converted_result, convert_legacy_record, digest
from tests.test_maintainer_results import fixture, evidence_for, file, manifest

GIT_ENV = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_SYSTEM": os.devnull, "GIT_TERMINAL_PROMPT": "0"}


def git(repo, *args, input=None):
    return subprocess.run(["git", "-C", str(repo), "-c", "core.hooksPath=" + os.devnull,
        "-c", "core.fsmonitor=false", "-c", "protocol.allow=never", *args], env=GIT_ENV,
        input=input, capture_output=True, check=True).stdout.decode().strip()


def commit(repo):
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Synthetic Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-m", "Original synthetic test data")
    return git(repo, "rev-parse", "HEAD")


def release_for(repo, ids, categories=None):
    sha = git(repo, "rev-parse", "HEAD")
    results = []
    for item_id in ids:
        category = (categories or {}).get(item_id, "scope_limited")
        record, _, binding, _ = fixture(item_id, category)
        record.update(source_commit=sha, tree_oid=git(repo, "rev-parse", sha + ":" + item_id))
        # Independent fixture oracle from authored working files, not production reader.
        full = []
        for p in sorted((repo / item_id).rglob("*")):
            if p.is_file() and not p.is_symlink():
                full.append(file(p.relative_to(repo / item_id).as_posix(), p.read_bytes(),
                                 "100755" if p.stat().st_mode & 0o111 else "100644"))
        binding["complete_files"] = full
        binding["readable_files"] = ([file("GUIDE.md", b"Existing synthetic sanitized artifact.\n")]
                                      if category == "sanitized" else [f for f in full if f["path"] == "GUIDE.md"])
        binding["scope_record_digest"] = digest(record)
        draft = convert_legacy_record(record, category=category, expected_record_digest=digest(record))
        proof = evidence_for(record, category, binding)
        results.append(bind_converted_result(draft, binding, publication_reviewed=True, **proof))
    m = manifest(results)
    m["source"] = {"repository": repo.as_uri(), "commit": sha}
    return m


def synthetic(repo, count=2, categories=None):
    repo.mkdir()
    git(repo, "init", "--template=")
    ids = [("skills/" if i % 2 == 0 else "experts/") + f"sample-{i:02}" for i in range(count)]
    for item in ids:
        folder = repo / item; folder.mkdir(parents=True)
        (folder / "GUIDE.md").write_text("# Synthetic guidance\nSummarize supplied text only.\n")
        (folder / "asset.bin").write_bytes(b"\x00retained synthetic attachment")
    commit(repo)
    return release_for(repo, ids, categories)


def simulated_host(request):
    return HostDecision(True, "synthetic-consent-event")


class MaintainerLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.repo = self.base / "original-source"
        self.root = self.base / "independent-data"
        self.manifest = synthetic(self.repo)
        self.service = MaintainerLibrary(self.root, consent_handler=simulated_host)

    def choose(self, m=None, ids=None, service=None):
        m = m or self.manifest
        return (service or self.service).choose(m, expected_digest=digest(m),
            selected_ids=ids or [r["id"] for r in m["results"] + m["exceptions"]])["job_id"]

    def admitted(self):
        job = self.choose()
        self.assertEqual(self.service.resume(job, local_repository=str(self.repo))["admitted"], 2)
        return job

    def test_more_than_ten_both_types_fixed_commit_scope_restart(self):
        repo = self.base / "twelve"; m = synthetic(repo, 12)
        job = self.choose(m)
        # Branch and working tree advance; pinned old commit still wins.
        (repo / "skills/sample-00/GUIDE.md").write_text("New branch content must not be selected.\n")
        commit(repo)
        state = self.service.resume(job, local_repository=str(repo))
        self.assertEqual((state["admitted"], state["selected_total"]), (12, 12))
        self.assertEqual(state["source_commit"], m["source"]["commit"])
        self.assertEqual(len(self.service.search(limit=100)), 12)
        for kind, ident in [("skill", "sample-00"), ("expert", "sample-01")]:
            value = MaintainerLibrary(self.root).read(ident, kind)
            self.assertIn("Summarize", value["body"])
            self.assertEqual(set(value["files"]), {"GUIDE.md"})
            self.assertEqual((value["retained_file_count"], value["readable_file_count"]), (2, 1))
            self.assertFalse(value["execution_authorized"])
        code = "from ach.maintainer_library import MaintainerLibrary;import sys,json;print(json.dumps(MaintainerLibrary(sys.argv[1]).read('sample-01','expert')))"
        child = subprocess.run([sys.executable, "-B", "-c", code, str(self.root)], capture_output=True, text=True, check=True)
        self.assertIn("Summarize", json.loads(child.stdout)["body"])

    def test_no_choice_decline_and_fake_accepted_never_enable(self):
        plain = MaintainerLibrary(self.root)
        with self.assertRaisesRegex(ValueError, "trusted host"):
            self.choose(service=plain)
        self.assertFalse(self.root.exists())
        fake = copy.deepcopy(self.manifest); fake["accepted"] = True
        with self.assertRaises(ValueError): self.choose(fake)
        declined = MaintainerLibrary(self.root, consent_handler=lambda request: HostDecision(False, "declined"))
        job = self.choose(service=declined)
        with patch.object(LocalGitSnapshot, "acquire", side_effect=AssertionError("must not acquire")):
            self.assertEqual(declined.resume(job, local_repository=str(self.repo))["admitted"], 0)
        self.assertFalse((declined._job(job) / "source.git").exists())

    def test_host_receives_exact_displayed_release_scope_and_hash(self):
        calls = []
        service = MaintainerLibrary(self.root, consent_handler=lambda request: calls.append(request) or simulated_host(request))
        job = self.choose(service=service, ids=["skills/sample-00"])
        self.assertEqual(calls[0]["manifest"], self.manifest)
        self.assertEqual(calls[0]["manifest_digest"], job)
        self.assertEqual(calls[0]["selected_ids"], ["skills/sample-00"])
        self.assertEqual(service.resume(job, local_repository=str(self.repo))["admitted"], 1)

    def test_actual_body_attachment_path_mode_missing_and_extra_are_per_item(self):
        job = self.admitted()
        folder = self.service._entry("skills/sample-00") / "complete"
        cases = ["body", "attachment", "path", "mode", "missing", "extra", "readable"]
        for case in cases:
            with self.subTest(case=case):
                guide, asset = folder / "GUIDE.md", folder / "asset.bin"
                original = guide.read_bytes(); attachment = asset.read_bytes()
                readable = folder.parent / "readable/GUIDE.md"
                if case == "body": guide.write_bytes(b"changed")
                if case == "attachment": asset.write_bytes(b"changed")
                if case == "path": guide.rename(folder / "renamed.md")
                if case == "mode": guide.chmod(0o755)
                if case == "missing": guide.unlink()
                if case == "extra": (folder / "extra").write_text("extra")
                if case == "readable": readable.write_bytes(b"changed")
                self.assertEqual(self.service.status(job)["admitted"], 1)
                with self.assertRaises((ValueError, OSError)): self.service.read("sample-00", "skill")
                self.assertIn("Summarize", self.service.read("sample-01", "expert")["body"])
                if case == "path": (folder / "renamed.md").rename(guide)
                if case == "extra": (folder / "extra").unlink()
                guide.write_bytes(original); guide.chmod(0o644); asset.write_bytes(attachment); readable.write_bytes(original)
        self.assertEqual(self.service.status(job)["admitted"], 2)

    def test_missing_download_piece_and_interruption_resume_idempotently(self):
        job = self.choose()
        with patch.object(self.service, "_admit", side_effect=KeyboardInterrupt("synthetic interruption before commit")):
            with self.assertRaises(KeyboardInterrupt): self.service.resume(job, local_repository=str(self.repo))
        download = self.service._job(job) / "downloads" / digest("skills/sample-00") / "complete"
        (download / "asset.bin").unlink()
        self.assertEqual(self.service.status(job)["admitted"], 0)
        state = self.service.resume(job, max_items=1)
        self.assertEqual((state["admitted"], state["processed_this_run"]), (1, 1))
        state = self.service.resume(job)
        self.assertEqual((state["admitted"], state["processed_this_run"]), (2, 1))
        before = (self.service._entry("skills/sample-00") / "entry.json").read_bytes()
        state = self.service.resume(job, local_repository=str(self.repo))
        self.assertEqual(state["processed_this_run"], 0)
        self.assertEqual(state["acquisition"]["copied_objects"], 0)
        self.assertEqual(before, (self.service._entry("skills/sample-00") / "entry.json").read_bytes())

    def test_interruption_after_entry_commit_counts_actual_files_not_progress(self):
        job = self.choose(); progress = self.service._progress
        def stop(job, item, state, reason=None):
            if state == "admitted": raise KeyboardInterrupt("synthetic process loss after atomic entry")
            return progress(job, item, state, reason)
        with patch.object(self.service, "_progress", side_effect=stop):
            with self.assertRaises(KeyboardInterrupt): self.service.resume(job, local_repository=str(self.repo))
        self.assertEqual(self.service.status(job)["admitted"], 1)
        self.assertEqual(MaintainerLibrary(self.root).resume(job)["admitted"], 2)

    def test_changed_download_never_overwritten_and_other_item_continues(self):
        job = self.choose()
        with patch.object(self.service, "_admit", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt): self.service.resume(job, local_repository=str(self.repo))
        path = self.service._job(job) / "downloads" / digest("skills/sample-00") / "complete/GUIDE.md"
        path.write_text("existing different bytes")
        self.assertEqual(self.service.resume(job)["admitted"], 1)
        self.assertEqual(path.read_text(), "existing different bytes")

    def test_different_release_cannot_overwrite_existing_content(self):
        self.admitted()
        path = self.repo / "skills/sample-00/GUIDE.md"; path.write_text("Different release.\n"); commit(self.repo)
        m = release_for(self.repo, [r["id"] for r in self.manifest["results"]]); m["release_id"] = "second"
        job = self.choose(m)
        self.assertEqual(self.service.resume(job, local_repository=str(self.repo))["admitted"], 0)
        self.assertIn("Summarize", self.service.read("sample-00", "skill")["body"])

    def test_withdrawal_blocks_same_instance_new_process_discovery_preserves_bytes(self):
        job = self.admitted()
        entry = self.service._entry("skills/sample-00"); raw = (entry / "complete/GUIDE.md").read_bytes()
        self.assertTrue(self.service.withdraw(job)["withdrawn"])
        self.assertEqual(self.service.status(job)["admitted"], 0)
        self.assertEqual(self.service.search(limit=100), [])
        with self.assertRaisesRegex(ValueError, "withdrawn"): self.service.read("sample-00", "skill")
        code = "from ach.maintainer_library import MaintainerLibrary;import sys;MaintainerLibrary(sys.argv[1]).read('sample-00','skill')"
        child = subprocess.run([sys.executable, "-B", "-c", code, str(self.root)], capture_output=True, text=True)
        self.assertNotEqual(child.returncode, 0); self.assertIn("withdrawn", child.stderr)
        self.assertEqual((entry / "complete/GUIDE.md").read_bytes(), raw)
        trust = json.loads((self.service._job(job) / "trust.json").read_text())
        self.assertEqual([e["kind"] for e in trust["events"]], ["choose", "withdraw"])

    def test_deselection_and_declined_withdrawal(self):
        job = self.admitted()
        self.choose(ids=["skills/sample-00"])
        self.assertEqual(self.service.status(job)["admitted"], 1)
        with self.assertRaisesRegex(ValueError, "deselected"): self.service.read("sample-01", "expert")
        service = MaintainerLibrary(self.root, consent_handler=lambda _: HostDecision(False, "keep"))
        self.assertFalse(service.withdraw(job)["withdrawn"])
        self.assertIn("Summarize", service.read("sample-00", "skill")["body"])

    def test_sources_config_hooks_filters_and_scripts_are_never_executed(self):
        marker = self.base / "must-not-exist"
        config = self.repo / ".git/config"
        config.write_text(config.read_text() + '\n[core]\n fsmonitor = "touch ' + str(marker) + '"\n[uploadpack]\n packObjectsHook = "touch ' + str(marker) + '"\n[filter "trap"]\n smudge = "touch ' + str(marker) + '"\n')
        hooks = self.repo / ".git/hooks"; hooks.mkdir(exist_ok=True)
        hook = hooks / "post-checkout"; hook.write_text("#!/bin/sh\ntouch " + str(marker)); hook.chmod(0o755)
        (self.repo / ".gitattributes").write_text("* filter=trap\n")
        (self.repo / "skills/sample-00/run.sh").write_text("#!/bin/sh\ntouch " + str(marker))
        # Uncommitted source script is not in the pinned tree, neither it nor hooks run.
        self.admitted()
        self.assertFalse(marker.exists())
        cached = self.service._job(digest(self.manifest)) / "source.git/config"
        self.assertNotIn("touch", cached.read_text())

    def test_source_links_gitlinks_lfs_and_unsafe_tree_paths_reject_per_item(self):
        for kind in ["symlink", "gitlink", "lfs", "unsafe"]:
            with self.subTest(kind=kind):
                repo = self.base / kind; m = synthetic(repo)
                if kind == "symlink":
                    (repo / "skills/sample-00/link").symlink_to("/tmp/not-read")
                    commit(repo)
                elif kind == "lfs":
                    (repo / "skills/sample-00/pointer").write_text("version https://git-lfs.github.com/spec/v1\noid sha256:" + "a"*64 + "\nsize 2\n")
                    commit(repo)
                else:
                    sha = git(repo, "rev-parse", "HEAD")
                    if kind == "gitlink":
                        git(repo, "update-index", "--add", "--cacheinfo", "160000,"+sha+",skills/sample-00/sub")
                        git(repo, "-c", "user.name=Synthetic", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false", "commit", "-m", "gitlink fixture")
                    else:
                        (repo / "skills/sample-00/bad\\name").write_text("inert")
                        commit(repo)
                # Bind manifest to new real commit/tree, preserving safe authored file inventory.
                m = release_for(repo, [r["id"] for r in m["results"]]) if kind != "unsafe" else m
                if kind == "unsafe":
                    # A/B rejects an unsafe inventory too; retain old allowed inventory and rebind source metadata only.
                    m["source"]["commit"] = git(repo, "rev-parse", "HEAD")
                    for r in m["results"]:
                        r["source"] = {"commit": m["source"]["commit"], "tree_oid": git(repo, "rev-parse", "HEAD:" + r["id"])}
                root = self.base / (kind + "-data")
                service = MaintainerLibrary(root, consent_handler=simulated_host)
                job = self.choose(m, service=service)
                self.assertEqual(service.resume(job, local_repository=str(repo))["admitted"], 1)

    def test_local_links_hardlinks_and_unsafe_paths_refused(self):
        job = self.admitted(); entry = self.service._entry("skills/sample-00")
        guide = entry / "readable/GUIDE.md"; original = guide.read_bytes(); guide.unlink()
        guide.symlink_to(self.repo / "skills/sample-00/GUIDE.md")
        self.assertEqual(self.service.status(job)["admitted"], 1)
        with self.assertRaises((ValueError, OSError)): self.service.read("sample-00", "skill")
        guide.unlink(); guide.write_bytes(original)
        os.link(guide, self.base / "external-link")
        self.assertEqual(self.service.status(job)["admitted"], 1)
        for path in ["../escape", "/absolute", "a//b", "a/./b", "a\\b", "a\nb"]:
            with self.subTest(path=path), self.assertRaises(ValueError): relative_path(path)

    def test_source_missing_objects_alternates_and_network_are_not_retried(self):
        job = self.choose()
        with self.assertRaisesRegex(ValueError, "canonical local"):
            self.service.resume(job, local_repository="https://example.invalid/repository")
        (self.repo / ".git/objects/info/alternates").write_text(str(self.base))
        with self.assertRaisesRegex(ValueError, "alternates"):
            self.service.resume(job, local_repository=str(self.repo))
        (self.repo / ".git/objects/info/alternates").unlink()
        sha = self.manifest["source"]["commit"]
        (self.repo / ".git/objects" / sha[:2] / sha[2:]).unlink()
        with self.assertRaisesRegex(ValueError, "object operation"):
            self.service.resume(job, local_repository=str(self.repo))
        self.assertEqual(self.service.status(job)["admitted"], 0)

    def test_sanitized_whole_file_requires_exact_existing_artifact(self):
        m = release_for(self.repo, [r["id"] for r in self.manifest["results"]], {"skills/sample-00": "sanitized"})
        job = self.choose(m)
        self.assertEqual(self.service.resume(job, local_repository=str(self.repo))["admitted"], 1)
        projection = self.base / "projection"; folder = projection / "skills/sample-00"; folder.mkdir(parents=True)
        (folder / "GUIDE.md").write_text("wrong")
        self.assertEqual(self.service.resume(job, projection_directory=str(projection))["admitted"], 1)
        (folder / "GUIDE.md").write_text("Existing synthetic sanitized artifact.\n")
        self.assertEqual(self.service.resume(job, projection_directory=str(projection))["admitted"], 2)
        self.assertIn("sanitized", self.service.read("sample-00", "skill")["body"])

    def test_progress_cannot_forge_actual_admission_and_manifest_change_rejected(self):
        job = self.choose(); path = self.service._job(job)
        (path / "progress.json").write_text(json.dumps({"skills/sample-00": {"state":"admitted", "content_enabled":True}}))
        self.assertEqual(self.service.status(job)["admitted"], 0)
        changed = copy.deepcopy(self.manifest); changed["statement"] = "changed"
        (path / "manifest.json").write_text(json.dumps(changed))
        with self.assertRaisesRegex(ValueError, "manifest changed"): self.service.status(job)

    def test_exceptions_remain_excluded_without_source_reads(self):
        m = copy.deepcopy(self.manifest)
        m["exceptions"] = [{"id":"skills/held", "category":"hold", "state":"excluded", "reason":"synthetic hold", "evidence_digest":digest({"fixture":"excluded index"})},
                           {"id":"experts/skipped", "category":"skip", "state":"excluded", "reason":"synthetic skip", "evidence_digest":digest({"fixture":"excluded index"})}]
        job = self.choose(m)
        state = self.service.resume(job, local_repository=str(self.repo))
        self.assertEqual((state["selected_total"],state["admitted"],state["exceptions_or_pending"]), (4,2,2))

    def test_independent_review_path_and_collision_guards_both_directions(self):
        from ach.reviewed_library import ReviewedLibrary
        from tests.test_reviewed_library import clean_review
        job = self.admitted()
        source = self.base / "legacy"; source.mkdir()
        (source / "SKILL.md").write_text("# Guide\nSummarize supplied text.\n")
        legacy = ReviewedLibrary(self.root)
        staged = legacy.prepare(source, "skill", "sample-00")
        record = clean_review(legacy.request(staged["import_id"]))
        self.assertEqual(legacy.submit(staged["import_id"], record)["status"], "conflict")
        other = legacy.prepare(source, "skill", "independent")
        self.assertEqual(legacy.submit(other["import_id"], clean_review(legacy.request(other["import_id"])))["status"], "admitted")
        self.service.withdraw(job)
        self.assertIn("Summarize", legacy.read("independent", "skill")["body"])
        other_root = self.base / "legacy-first"; old = ReviewedLibrary(other_root)
        staged = old.prepare(source, "skill", "sample-00")
        old.submit(staged["import_id"], clean_review(old.request(staged["import_id"])))
        service = MaintainerLibrary(other_root, consent_handler=simulated_host)
        job2 = self.choose(service=service)
        self.assertEqual(service.resume(job2, local_repository=str(self.repo))["admitted"], 1)
        self.assertIn("Summarize", old.read("sample-00", "skill")["body"])

    def test_mcp_live_discovery_typed_reads_withdrawal_and_default_adapter_gap(self):
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        with patch.dict(sys.modules, dict(zip(("mcp","mcp.server","mcp.server.fastmcp"), fake_mcp_modules()))):
            server = create_server(self.root, maintainer_consent_handler=simulated_host)
            default = create_server(self.base / "no-adapter")
        tools = server.tools
        self.assertFalse(default.tools["get_maintainer_library_contract"]()["trusted_host_adapter_configured"])
        with self.assertRaisesRegex(ValueError, "trusted host"):
            default.tools["choose_maintainer_release"](self.manifest,digest(self.manifest),["skills/sample-00"])
        job = tools["choose_maintainer_release"](self.manifest,digest(self.manifest),[r["id"] for r in self.manifest["results"]])["job_id"]
        self.assertEqual(asyncio.run(tools["resume_maintainer_release"](job,str(self.repo)))["admitted"],2)
        self.assertEqual(len(tools["search_capabilities"]("Summarize")["items"]),2)
        self.assertIn("Summarize",tools["inspect_skill"]("sample-00")["body"])
        self.assertIn("Summarize",tools["get_expert_playbook"]("sample-01")["body"])
        self.assertNotIn("body",tools["get_capability_card"]("sample-01","expert"))
        tools["withdraw_maintainer_release"](job)
        self.assertEqual(tools["search_capabilities"]("Summarize")["items"],[])
        with self.assertRaises(ValueError):tools["inspect_skill"]("sample-00")

    def test_transfer_crash_slots_resume_before_and_after_publication(self):
        root = self.base / "transfers" / "complete"; root.mkdir(parents=True)
        slots = root.parent / ".ach-transfers"; slots.mkdir()
        token = hashlib.sha256(b"complete/GUIDE.md").hexdigest()
        temporary = slots / token
        temporary.write_bytes(b"incomplete")
        self.assertTrue(write_once(root, "GUIDE.md", b"finished"))
        (root / "GUIDE.md").unlink(); slots.mkdir()
        temporary.write_bytes(b"finished")
        os.link(temporary, root / "GUIDE.md")
        self.assertFalse(write_once(root, "GUIDE.md", b"finished"))
        self.assertEqual(read_regular(root, "GUIDE.md")[0], b"finished")
        self.assertFalse(slots.exists())

    def test_packed_objects_and_inert_executable_mode_are_preserved_not_run(self):
        script = self.repo / "skills/sample-00/inert.sh"
        marker = self.base / "not-executed"
        script.write_text("#!/bin/sh\ntouch " + str(marker) + "\n"); script.chmod(0o755)
        commit(self.repo)
        m = release_for(self.repo, [r["id"] for r in self.manifest["results"]])
        git(self.repo, "repack", "-ad")
        job = self.choose(m)
        self.assertEqual(self.service.resume(job, local_repository=str(self.repo))["admitted"], 2)
        stored = self.service._entry("skills/sample-00") / "complete/inert.sh"
        self.assertTrue(stored.stat().st_mode & 0o111)
        self.assertNotIn("inert.sh", self.service.read("sample-00", "skill")["files"])
        self.assertFalse(marker.exists())

    def test_missing_one_git_blob_is_pending_then_recovers_without_reauditing(self):
        (self.repo / "skills/sample-00/asset.bin").write_bytes(b"\x00unique synthetic attachment")
        commit(self.repo)
        m = release_for(self.repo, [r["id"] for r in self.manifest["results"]])
        oid = git(self.repo, "rev-parse", "HEAD:skills/sample-00/asset.bin")
        object_path = self.repo / ".git/objects" / oid[:2] / oid[2:]
        saved = object_path.read_bytes(); object_path.unlink()
        job = self.choose(m)
        self.assertEqual(self.service.resume(job, local_repository=str(self.repo))["admitted"], 1)
        self.assertEqual(self.service.status(job)["items"][1]["state"], "pending_content")
        object_path.write_bytes(saved)
        self.assertEqual(self.service.resume(job, local_repository=str(self.repo))["admitted"], 2)
