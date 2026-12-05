"""C3 offline-only acceptance: original Git fixtures and injected transfers.

Every test forbids actual socket connections and any subprocess fetch command.
The production Git worker is inspected through a fake runner, never launched.
"""
import asyncio
import copy
import fcntl
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import Mock, patch

from ach.local_git_source import LocalGitSnapshot
from ach import __version__
from ach.maintainer_library import MaintainerLibrary
from ach.maintainer_results import digest
from ach.remote_git_source import GitHTTPSFetcher, RemoteFetchError, SharedRemoteSnapshot, _run_fetch, acquisition_plan, source_identity
from ach.release_session import ReleaseSession
from tests.test_maintainer_library import commit, git, release_for, simulated_host, synthetic
from tests.test_release_session import Host


REPOSITORY = "https://github.com/ach-synthetic-fixture/original-source"


class RemoteGitSourceTests(unittest.TestCase):
    def setUp(self):
        popen = subprocess.Popen
        def offline_process(args, *rest, **kwargs):
            if isinstance(args, (str, bytes)) or "fetch" in args:
                raise AssertionError("real network/shell process forbidden in C3 tests")
            return popen(args, *rest, **kwargs)
        for guard in (patch("subprocess.Popen", side_effect=offline_process),
                      patch.object(socket.socket, "connect", side_effect=AssertionError("real network forbidden")),
                      patch.object(socket.socket, "connect_ex", side_effect=AssertionError("real network forbidden"))):
            guard.start(); self.addCleanup(guard.stop)
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve(); self.repo = self.base / "source"; self.root = self.base / "data"
        self.manifest = synthetic(self.repo, 12); self.manifest["source"]["repository"] = REPOSITORY
        self.calls = []; self.mutation = None
        def transfer(source, snapshot):
            self.calls.append(dict(source)); snapshot.acquire(self.repo)
            if self.mutation:
                self.mutation(snapshot)
        self.transfer = transfer
        self.service = self.new_service()

    def new_service(self, root=None, transport=None):
        return MaintainerLibrary(root or self.root, consent_handler=simulated_host,
                                 source_transport=transport or self.transfer)

    def choose(self, manifest=None, ids=None, service=None):
        m = manifest or self.manifest
        return (service or self.service).choose(m, expected_digest=digest(m),
            selected_ids=ids or [r["id"] for r in m["results"] + m["exceptions"]])["job_id"]

    def manager(self, manifest=None, transport=None):
        return SharedRemoteSnapshot(self.root / ".maintainer-library/sources",
                                    (manifest or self.manifest)["source"], transport=transport or self.transfer)

    def test_fixed_remote_twelve_items_restart_scope_and_withdrawal(self):
        job = self.choose()
        (self.repo / "skills/sample-00/GUIDE.md").write_text("New branch must not replace pinned content.\n"); commit(self.repo)
        first = self.service.resume(job, fetch_remote=True, max_items=5)
        self.assertEqual((first["admitted"], first["processed_this_run"]), (5, 5))
        self.assertEqual(first["source_repository"], REPOSITORY)
        code = """import json,sys
from ach import __version__
assert __version__ == sys.argv[3]
def offline(event, values):
    if event in {'socket.connect','socket.getaddrinfo','socket.gethostbyname'} or (event == 'subprocess.Popen' and 'fetch' in values[1]):
        raise AssertionError('child process must stay offline')
sys.addaudithook(offline)
from ach.maintainer_library import MaintainerLibrary
service = MaintainerLibrary(sys.argv[1])
state = service.resume(sys.argv[2])
print(json.dumps({'state':state,'visible':len(service.search(limit=100))}))
"""
        def restarted():
            child = subprocess.run([sys.executable, "-B", "-c", code, str(self.root), job, __version__],
                                   capture_output=True, text=True, check=True)
            return json.loads(child.stdout)
        second = restarted()["state"]
        self.assertEqual((second["admitted"], second["acquisition"]["status"]), (12, "cached"))
        self.assertEqual(len(self.calls), 1)
        for kind, name in (("skill", "sample-00"), ("expert", "sample-01")):
            value = self.new_service().read(name, kind)
            self.assertIn("Summarize", value["body"])
            self.assertEqual(set(value["files"]), {"GUIDE.md"})
            self.assertEqual(value["retained_file_count"], 2)
            self.assertFalse(value["execution_authorized"])
        self.service.withdraw(job)
        withdrawn = restarted()
        self.assertEqual((withdrawn["state"]["admitted"], withdrawn["visible"]), (0, 0))
        self.assertTrue(self.manager().cache.exists())
        self.assertEqual(len(self.calls), 1)

    def test_shared_snapshot_across_release_jobs_and_no_per_package_fetch(self):
        first = self.choose(ids=["skills/sample-00"])
        self.assertEqual(self.service.resume(first, fetch_remote=True)["admitted"], 1)
        other = copy.deepcopy(self.manifest); other["release_id"] = "second-result-set"
        second = self.choose(other, ["experts/sample-01"])
        state = self.new_service().resume(second, fetch_remote=True)
        self.assertEqual((state["admitted"], state["acquisition"]["status"]), (1, "cached"))
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.service.resume(second)["processed_this_run"], 0)

    def test_same_commit_different_repository_never_reuses_origin(self):
        job = self.choose(ids=["skills/sample-00"])
        self.service.resume(job, fetch_remote=True)
        other = copy.deepcopy(self.manifest); other["source"]["repository"] = "https://github.com/another-fixture/original-source"
        second = self.choose(other, ["experts/sample-01"])
        self.assertEqual(self.service.resume(second)["acquisition"]["status"], "needs_explicit_fetch")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.service.resume(second, fetch_remote=True)["admitted"], 1)
        self.assertNotEqual(self.manager().key, self.manager(other).key)
        self.assertEqual([x["repository"] for x in self.calls], [REPOSITORY, other["source"]["repository"]])

    def test_no_trust_no_implicit_fetch_and_no_local_uri_substitution(self):
        job = self.choose()
        self.assertEqual(self.service.resume(job)["acquisition"]["status"], "needs_explicit_fetch")
        self.assertEqual(self.calls, [])
        with self.assertRaisesRegex(ValueError, "remote identity"):
            self.service.resume(job, local_repository=str(self.repo), fetch_remote=True)
        self.assertEqual(self.calls, [])
        self.service.withdraw(job)
        self.assertEqual(self.service.resume(job, fetch_remote=True)["admitted"], 0)
        self.assertEqual(self.calls, [])
        local = copy.deepcopy(self.manifest); local["source"]["repository"] = self.repo.as_uri()
        localjob = self.choose(local)
        with self.assertRaisesRegex(ValueError, "local source"):
            self.service.resume(localjob, fetch_remote=True)

    def test_selected_exceptions_do_not_fetch_and_unselected_bytes_not_exposed(self):
        m = copy.deepcopy(self.manifest)
        removed = m["results"].pop()
        m["exceptions"] = [{"id": removed["id"], "category": "hold", "state": "excluded",
                            "reason": "Original synthetic exception", "evidence_digest": digest({"synthetic": "hold"})}]
        onlyhold = self.choose(m, [removed["id"]])
        self.assertEqual(self.service.resume(onlyhold, fetch_remote=True)["acquisition"]["status"], "no_selected_results")
        self.assertEqual(self.calls, [])
        job = self.choose(m, ["skills/sample-00", removed["id"]])
        self.assertEqual(self.service.resume(job, fetch_remote=True)["admitted"], 1)
        record = json.loads((self.manager(m).cache / "ach-snapshot.json").read_text())
        self.assertTrue(any(e["path"].startswith(removed["id"] + "/") for e in record["tree_index"]))
        self.assertEqual(len(self.service.search(limit=100)), 1)
        with self.assertRaises((ValueError, OSError)):
            self.service.read(removed["id"].split("/")[1], "expert")
        self.assertFalse((self.manager(m).cache / "skills").exists())

    def test_truncated_transfer_no_publish_then_explicit_same_source_resume(self):
        job = self.choose()
        def interrupted(snapshot):
            raise RemoteFetchError("network_unavailable", "synthetic truncated stream")
        self.mutation = interrupted
        failed = self.service.resume(job, fetch_remote=True)
        self.assertEqual((failed["admitted"], failed["acquisition"]["status"]), (0, "network_unavailable"))
        self.assertFalse(self.manager().cache.exists())
        self.assertEqual(list((self.manager().base / "transfers").iterdir()), [])
        self.assertEqual(self.service.resume(job)["acquisition"]["status"], "needs_explicit_fetch")
        self.assertEqual(len(self.calls), 1)
        self.mutation = None
        self.assertEqual(self.service.resume(job, fetch_remote=True)["admitted"], 12)
        self.assertEqual(self.calls[0], self.calls[1])

    def test_missing_or_corrupt_object_never_publishes_snapshot(self):
        oid = git(self.repo, "rev-parse", self.manifest["source"]["commit"] + ":skills/sample-00/GUIDE.md")
        for mode in ("missing", "corrupt"):
            with self.subTest(mode=mode):
                service = self.new_service(self.base / mode)
                job = self.choose(service=service)
                def damage(snapshot):
                    path = snapshot.cache / "objects" / oid[:2] / oid[2:]
                    if mode == "missing": path.unlink()
                    else: path.write_bytes(b"truncated original fixture object")
                self.mutation = damage
                state = service.resume(job, fetch_remote=True)
                self.assertEqual((state["admitted"], state["acquisition"]["status"]), (0, "source_integrity_failure"))
                self.assertFalse((service.base / "sources" / digest(self.manifest["source"]) / "snapshot.git").exists())

    def test_changed_cache_preserved_without_automatic_refetch(self):
        job = self.choose(); self.service.resume(job, fetch_remote=True, max_items=1)
        cache = self.manager().cache
        oid = self.manifest["source"]["commit"]; path = cache / "objects" / oid[:2] / oid[2:]
        path.write_bytes(b"changed cache")
        state = self.new_service().resume(job, fetch_remote=True)
        self.assertEqual((state["admitted"], state["acquisition"]["status"]), (1, "cache_invalid"))
        self.assertEqual(path.read_bytes(), b"changed cache")
        self.assertEqual(len(self.calls), 1)

    def test_false_cache_origin_or_index_does_not_authorize_reuse(self):
        job = self.choose(); self.service.resume(job, fetch_remote=True, max_items=1)
        receipt = self.manager().cache / "ach-snapshot.json"; original = receipt.read_bytes()
        for key, value in (("source", {**self.manifest["source"], "repository": "https://github.com/wrong/repo"}), ("tree_index", [])):
            record = json.loads(original); record[key] = value; receipt.write_text(json.dumps(record))
            self.assertEqual(self.service.resume(job, fetch_remote=True)["acquisition"]["status"], "cache_invalid")
        self.assertEqual(len(self.calls), 1)

    def test_paths_modes_types_and_lfs_changes_fail_only_selected_item(self):
        for change in ("path", "mode", "symlink", "lfs"):
            with self.subTest(change=change):
                repo = self.base / ("source-" + change); manifest = synthetic(repo, 2)
                path = repo / "skills/sample-00/GUIDE.md"
                if change == "path": path.rename(path.with_name("renamed.md"))
                elif change == "mode": path.chmod(0o755)
                elif change == "symlink": path.unlink(); path.symlink_to("asset.bin")
                else: path.write_text("version https://git-lfs.github.com/spec/v1\noid sha256:" + "a"*64 + "\nsize 100\n")
                commit(repo)
                sha = git(repo, "rev-parse", "HEAD"); manifest["source"] = {"repository": REPOSITORY, "commit": sha}
                for result in manifest["results"]: result["source"]["commit"] = sha
                service = self.new_service(self.base / change, transport=lambda source, snapshot: snapshot.acquire(repo))
                job = self.choose(manifest, service=service); state = service.resume(job, fetch_remote=True)
                self.assertEqual(state["admitted"], 1)
                self.assertEqual(next(i for i in state["items"] if i["type"] == "skill")["state"], "pending_content")
                self.assertIn("Summarize", service.read("sample-01", "expert")["body"])

    def test_cached_download_interruption_and_conflicting_bytes_do_not_overwrite(self):
        job = self.choose()
        with patch.object(self.service, "_admit", side_effect=KeyboardInterrupt("synthetic interruption")):
            with self.assertRaises(KeyboardInterrupt): self.service.resume(job, fetch_remote=True)
        path = self.service._job(job) / "downloads" / digest("skills/sample-00") / "complete/GUIDE.md"
        path.write_bytes(b"different existing content")
        state = self.new_service().resume(job)
        self.assertEqual(state["admitted"], 11)
        self.assertEqual(path.read_bytes(), b"different existing content")
        self.assertEqual(len(self.calls), 1)

    def test_crash_after_atomic_snapshot_publication_reuses_cache(self):
        job = self.choose()
        with patch.object(SharedRemoteSnapshot, "_ready", side_effect=KeyboardInterrupt("after publish")):
            with self.assertRaises(KeyboardInterrupt): self.service.resume(job, fetch_remote=True)
        self.assertTrue((self.manager().cache / "ach-snapshot.json").exists())
        self.assertEqual(self.new_service().resume(job)["admitted"], 12)
        self.assertEqual(len(self.calls), 1)

    def test_http_refusals_persist_stop_and_never_replay_or_change_source(self):
        for code in (401, 403, 429):
            with self.subTest(code=code):
                calls = []
                def runner(args, **kwargs):
                    calls.append(args); kwargs["stderr"].write(f"fatal: The requested URL returned error: {code}\n".encode())
                    return types.SimpleNamespace(returncode=128)
                service = self.new_service(self.base / str(code), GitHTTPSFetcher(runner))
                job = self.choose(service=service)
                first = service.resume(job, fetch_remote=True)
                self.assertEqual(first["acquisition"]["http_status"], code)
                self.assertTrue(first["acquisition"]["stopped"])
                self.assertEqual(service.resume(job, fetch_remote=True)["admitted"], 0)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][-2:], [REPOSITORY, self.manifest["source"]["commit"]])

    def test_offline_timeout_and_redirect_are_honest_without_alternatives(self):
        for failure in ("offline", "timeout", "redirect"):
            calls = []
            def runner(args, **kwargs):
                calls.append(args)
                if failure == "timeout": raise subprocess.TimeoutExpired(args, 60)
                kwargs["stderr"].write(b"redirect location refused" if failure == "redirect" else b"Could not resolve host: github.com")
                return types.SimpleNamespace(returncode=128)
            service = self.new_service(self.base / failure, GitHTTPSFetcher(runner)); job = self.choose(service=service)
            state = service.resume(job, fetch_remote=True)
            self.assertEqual(state["admitted"], 0)
            self.assertEqual(state["acquisition"]["status"], "redirect_refused" if failure == "redirect" else "network_unavailable")
            self.assertFalse(state["acquisition"]["alternate_route"])
            self.assertEqual(len(calls), 1)

    def test_transfer_with_progress_can_run_longer_than_five_minutes(self):
        staging = self.base / "slow-transfer.git"; staging.mkdir()
        snapshot = LocalGitSnapshot(staging, self.manifest["source"]["commit"])
        elapsed = [0]
        process = Mock(pid=999999)
        def wait(timeout=None):
            if timeout is None:
                return -9
            elapsed[0] += 200
            (staging / "transfer-part").write_bytes(b"x" * elapsed[0])
            if elapsed[0] >= 600:
                return 0
            raise subprocess.TimeoutExpired("synthetic-fetch", timeout)
        process.wait.side_effect = wait
        with patch("ach.remote_git_source.subprocess.Popen", return_value=process), \
             patch("ach.remote_git_source.time.monotonic", side_effect=lambda: elapsed[0]), \
             patch("ach.remote_git_source.os.killpg") as kill:
            result = GitHTTPSFetcher()(self.manifest["source"], snapshot)
        self.assertEqual(result["git_exit_code"], 0)
        self.assertEqual(elapsed[0], 600)
        kill.assert_not_called()

    def test_transport_uses_fixed_https_clean_environment_and_child_limits(self):
        captured = []
        def runner(args, **kwargs):
            captured.append((args, kwargs)); return types.SimpleNamespace(returncode=0)
        staging = self.base / "bare.git"; snapshot = LocalGitSnapshot(staging, self.manifest["source"]["commit"])
        staging.mkdir()
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://unexpected.invalid", "GIT_CONFIG_GLOBAL": "/unexpected", "GIT_ASKPASS": "/unexpected"}):
            GitHTTPSFetcher(runner)(self.manifest["source"], snapshot)
        args, kw = captured[0]
        self.assertEqual(args[-2:], [REPOSITORY, snapshot.commit])
        for flag in ("--depth=1", "--no-tags", "--no-write-fetch-head", "--recurse-submodules=no", "--no-auto-maintenance",
                     "http.followRedirects=false", "credential.helper=", "http.sslVerify=true", "http.proxy=", "protocol.allow=never",
                     "http.lowSpeedLimit=1", "http.lowSpeedTime=300"):
            self.assertIn(flag, args)
        self.assertIn("RLIMIT_FSIZE", args[4]); self.assertEqual(kw["timeout"], 7200)
        self.assertNotIn("HTTPS_PROXY", kw["env"]); self.assertEqual(kw["env"]["GIT_CONFIG_GLOBAL"], os.devnull)
        self.assertEqual(kw["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_source_parser_refuses_credentials_branches_mirrors_and_protocols(self):
        for repository in ("https://user:secret@github.com/a/b", "http://github.com/a/b", "ssh://git@github.com/a/b",
                           "https://mirror.invalid/a/b", REPOSITORY + ".git", REPOSITORY + "/", REPOSITORY + "?token=x",
                           "https://github.com/a/../b", "file:///tmp/cache"):
            with self.subTest(repository=repository), self.assertRaises(ValueError):
                source_identity({"repository": repository, "commit": "a"*40})
        with self.assertRaises(ValueError): source_identity({"repository": REPOSITORY, "commit": "main"})
        self.assertEqual(self.calls, [])

    def test_object_limits_links_and_alternates_refuse_snapshot(self):
        for kind in ("alternates", "link", "limit"):
            service = self.new_service(self.base / kind); job = self.choose(service=service)
            def change(snapshot):
                if kind == "alternates": (snapshot.cache / "objects/info/alternates").write_text("/unselected\n")
                if kind == "link": (snapshot.cache / "objects/aa").symlink_to(self.repo / ".git/objects")
            self.mutation = change
            with patch("ach.remote_git_source.MAX_EXPANDED_BYTES", 1 if kind == "limit" else 2_000_000_000):
                state = service.resume(job, fetch_remote=True)
            self.assertEqual((state["admitted"], state["acquisition"]["status"]), (0, "capacity_exceeded" if kind == "limit" else "source_integrity_failure"))

    def test_session_confirmation_discloses_whole_snapshot_without_enabling(self):
        path = self.base / "release.json"; path.write_text(json.dumps(self.manifest))
        product = ReleaseSession(self.root, [path]); host = Host()
        preview = product.preview(host, digest(self.manifest), scope="selected", selected_ids=["skills/sample-00"])
        self.assertIn("unselected/hold", preview["source_acquisition"]["snapshot_scope"])
        outcome = asyncio.run(product.confirm(host, preview["preview_id"]))
        self.assertEqual(outcome["status"], "choice_recorded")
        display = json.loads(host.calls[0][0].split("\n", 1)[1])
        self.assertEqual(display["source_acquisition"]["source"], self.manifest["source"])
        self.assertFalse(self.manager().cache.exists())
        self.assertEqual(self.calls, [])

    def test_shallow_boundary_is_exact_and_cache_receipt_binds_it(self):
        job = self.choose()
        self.mutation = lambda snapshot: (snapshot.cache / "shallow").write_text(snapshot.commit + "\n")
        self.assertEqual(self.service.resume(job, fetch_remote=True, max_items=1)["admitted"], 1)
        self.assertEqual(self.new_service().resume(job)["admitted"], 12)
        (self.manager().cache / "shallow").write_text("0"*40 + "\n")
        self.assertEqual(self.service.resume(job, fetch_remote=True)["acquisition"]["status"], "cache_invalid")
        self.assertEqual(len(self.calls), 1)

    def test_timeout_or_cancellation_terminates_entire_worker_group(self):
        for error in (subprocess.TimeoutExpired(["synthetic"], 60), KeyboardInterrupt()):
            process = Mock(pid=999999); process.wait.side_effect = [error, -9]
            with patch("ach.remote_git_source.subprocess.Popen", return_value=process) as launch, patch("ach.remote_git_source.os.killpg") as kill:
                with self.assertRaises(type(error)):
                    _run_fetch(["synthetic-never-executed"], env={}, cwd=self.base, stdout=None, stderr=None, timeout=60)
                self.assertTrue(launch.call_args.kwargs["start_new_session"])
                kill.assert_called_once(); self.assertEqual(kill.call_args.args[0], 999999)
                self.assertEqual(process.wait.call_count, 2)

    def test_fetch_group_stops_if_its_parent_process_is_killed(self):
        marker, pid_file = self.base / 'ticks', self.base / 'child-pid'
        child_code = ("import os,sys,time; from pathlib import Path; "
                      "Path(sys.argv[2]).write_text(str(os.getpid())); f=open(sys.argv[1],'ab',buffering=0)\n"
                      "while True:\n f.write(b'x'); time.sleep(.05)")
        parent_code = ("import subprocess,sys; from ach.remote_git_source import _run_fetch; "
                       "_run_fetch([sys.executable,'-I','-c',sys.argv[1],sys.argv[2],sys.argv[3]],"
                       "env={},cwd='/',stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30,guard=lambda:None)")
        parent = subprocess.Popen([sys.executable, '-I', '-c', parent_code, child_code, str(marker), str(pid_file)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        child_pid = None
        try:
            for _ in range(200):
                if pid_file.exists() and marker.exists() and marker.stat().st_size: break
                if parent.poll() is not None: self.fail('synthetic parent exited early')
                time.sleep(0.01)
            self.assertTrue(pid_file.exists())
            child_pid = int(pid_file.read_text())
            parent.kill(); parent.wait(timeout=5)
            time.sleep(0.3)
            before = marker.stat().st_size
            time.sleep(0.4)
            self.assertEqual(marker.stat().st_size, before)
        finally:
            if parent.poll() is None:
                parent.kill(); parent.wait(timeout=5)
            if child_pid is not None:
                try: os.killpg(child_pid, signal.SIGKILL)
                except ProcessLookupError: pass

    def test_background_fetch_keeps_its_lock_until_the_child_stops(self):
        marker, pid_file, lock_path = self.base / 'ticks', self.base / 'child-pid', self.base / 'background.lock'
        child_code = ("import os,sys,time; from pathlib import Path; os.fstat(int(sys.argv[3])); "
                      "Path(sys.argv[2]).write_text(str(os.getpid())); f=open(sys.argv[1],'ab',buffering=0)\n"
                      "while True:\n f.write(b'x'); time.sleep(.05)")
        parent_code = ("import fcntl,os,subprocess,sys; from ach.remote_git_source import _run_fetch,_BACKGROUND_LOCK_FD; "
                       "fd=os.open(sys.argv[4],os.O_CREAT|os.O_RDWR,0o600); fcntl.flock(fd,fcntl.LOCK_EX); "
                       "_BACKGROUND_LOCK_FD.set(fd); "
                       "_run_fetch([sys.executable,'-I','-c',sys.argv[1],sys.argv[2],sys.argv[3],str(fd)],"
                       "env={},cwd='/',stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,timeout=30,guard=lambda:None)")
        parent = subprocess.Popen([sys.executable, '-I', '-c', parent_code, child_code, str(marker), str(pid_file), str(lock_path)],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        child_pid = None
        try:
            for _ in range(200):
                if pid_file.exists() and marker.exists() and marker.stat().st_size: break
                if parent.poll() is not None: self.fail('synthetic parent exited early')
                time.sleep(0.01)
            self.assertTrue(pid_file.exists())
            child_pid = int(pid_file.read_text())
            parent.kill(); parent.wait(timeout=5)
            with lock_path.open('rb') as lock:
                for _ in range(200):
                    try:
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(0.01)
                else:
                    self.fail('background lock did not release')
                before = marker.stat().st_size
                time.sleep(0.3)
                self.assertEqual(marker.stat().st_size, before)
        finally:
            if parent.poll() is None:
                parent.kill(); parent.wait(timeout=5)
            if child_pid is not None:
                try: os.killpg(child_pid, signal.SIGKILL)
                except ProcessLookupError: pass

    def test_authentication_error_without_http_code_stops_without_guessing(self):
        calls = []
        def runner(args, **kwargs):
            calls.append(args); kwargs["stderr"].write(b"fatal: could not read Username: terminal prompts disabled")
            return types.SimpleNamespace(returncode=128)
        service = self.new_service(transport=GitHTTPSFetcher(runner)); job = self.choose(service=service)
        state = service.resume(job, fetch_remote=True)
        self.assertEqual(state["acquisition"]["status"], "access_denied")
        self.assertIsNone(state["acquisition"]["http_status"])
        self.assertTrue(service.status(job)["last_acquisition"]["stopped"])
        service.resume(job, fetch_remote=True); self.assertEqual(len(calls), 1)
