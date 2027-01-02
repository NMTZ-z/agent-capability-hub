"""One fixed GitHub HTTPS snapshot, shared by source identity, never checked out.

Transport is injectable for offline acceptance. Cache paths never stand in for
the upstream identity. Unselected objects may be retained, never exposed here.
"""
from __future__ import annotations

from contextvars import ContextVar
from functools import lru_cache
import hashlib
import errno
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time

from .local_git_source import LocalGitSnapshot, MAX_BYTES, read_regular, relative_path, safe_path, write_once
from .source_capacity import CapacityError, SourceBudget, MAX_SNAPSHOT_BYTES
from .maintainer_results import digest
from .reviewed_library import _json

MAX_OBJECTS = 100000
MAX_EXPANDED_BYTES = 2_000_000_000
MAX_SOURCE_OBJECT_BYTES = 128_000_000  # Opaque acquisition only; package/read limit remains 8 MB.
MAX_TREE_ENTRIES = 100000
FETCH_TIMEOUT_SECONDS = 7200  # shortcut: transfers over two hours stop; add resumable transfer for slower links.
FETCH_LOW_SPEED_SECONDS = 300
FETCH_LOW_SPEED_BYTES_PER_SECOND = 1
_BACKGROUND_LOCK_FD = ContextVar("ach_background_acquisition_lock_fd", default=None)


_FETCH_WATCHDOG = """\
import os, signal, sys
fd = int(sys.argv[1])
if os.fork() == 0:
    try:
        while os.read(fd, 1):
            pass
    finally:
        try:
            os.killpg(os.getpgrp(), signal.SIGKILL)
        except ProcessLookupError:
            pass
        os._exit(0)
os.close(fd)
os.execv(sys.argv[2], sys.argv[2:])
"""


def _run_fetch(command, *, env, cwd, stdout, stderr, timeout, check=False, guard=None):
    """Keep the helper group tied to this process, including hard shutdowns."""
    if guard is not None:
        guard()
    read_fd, write_fd = os.pipe()
    try:
        try:
            background_fd = _BACKGROUND_LOCK_FD.get()
            inherited_fds = (read_fd,) if background_fd is None else (read_fd, background_fd)
            process = subprocess.Popen([sys.executable, '-I', '-B', '-c', _FETCH_WATCHDOG, str(read_fd), *command],
                                       env=env, cwd=cwd, stdout=stdout, stderr=stderr,
                                       start_new_session=True, pass_fds=inherited_fds)
        finally:
            os.close(read_fd)
        try:
            if guard is None:
                return subprocess.CompletedProcess(command, process.wait(timeout=timeout))
            deadline = time.monotonic() + timeout
            while True:
                guard()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    result = subprocess.CompletedProcess(command, process.wait(timeout=min(0.2, remaining)))
                    guard()
                    return result
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
            raise
    finally:
        os.close(write_fd)


class RemoteFetchError(ValueError):
    def __init__(self, status, message, *, http_status=None, stopped=False, diagnostic=None):
        super().__init__(message)
        self.status, self.http_status, self.stopped = status, http_status, stopped
        self.diagnostic = diagnostic

    def receipt(self):
        return {"status": self.status, "detail": str(self), "http_status": self.http_status,
                "stopped": self.stopped, "automatic_retry": False, "alternate_route": False,
                "diagnostic": self.diagnostic}


def _io_error(error, budget=None):
    if isinstance(error, CapacityError):
        status, dimension = error.status, error.dimension
    elif error.errno in {errno.ENOSPC, errno.EDQUOT}:
        status, dimension = 'disk_insufficient', 'filesystem_space_or_quota'
    elif error.errno == errno.EFBIG:
        status, dimension = 'capacity_exceeded', 'child_file_bytes'
    else:
        status, dimension = 'local_io_failure', 'filesystem_io'
    return RemoteFetchError(status, 'fixed source local resource failure; no automatic retry',
                            diagnostic={'category': dimension, 'budget': budget.receipt() if budget else None})


def _stream_identity(root, relative, limit):
    """Hash large pack files in bounded memory with no-follow descriptor traversal."""
    relative_path(relative)
    descriptors = []
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptors.append(os.open(root, flags))
        parts = relative.split('/')
        for part in parts[:-1]:
            descriptors.append(os.open(part, flags, dir_fd=descriptors[-1]))
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptors[-1])
        with os.fdopen(descriptor, 'rb') as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise ValueError('only regular non-hardlinked object files supported')
            if before.st_size > limit:
                raise CapacityError('capacity_exceeded', 'compressed_snapshot_bytes')
            size, sha = 0, hashlib.sha256()
            while chunk := stream.read(1_048_576):
                size += len(chunk)
                if size > limit:
                    raise CapacityError('capacity_exceeded', 'compressed_snapshot_bytes')
                sha.update(chunk)
            after = os.fstat(stream.fileno())
            if size != before.st_size or (before.st_size, before.st_mtime_ns, before.st_mode) != (after.st_size, after.st_mtime_ns, after.st_mode):
                raise ValueError('object file changed during hashing')
            return {'path': 'objects/' + relative, 'bytes': size, 'sha256': sha.hexdigest(),
                    'mode': '100755' if before.st_mode & 0o111 else '100644'}
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def source_identity(source):
    if not isinstance(source, dict) or set(source) != {"repository", "commit"}:
        raise ValueError("exact repository and commit required")
    repository, commit = source["repository"], source["commit"]
    if (not isinstance(repository, str) or not re.fullmatch(
            r"https://github\.com/[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", repository)
            or repository.endswith(".git")):
        raise ValueError("canonical https://github.com/OWNER/REPO required; no credentials, suffix, redirects or other providers")
    if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("full fixed commit required; no branches or tags")
    return {"repository": repository, "commit": commit}


def acquisition_plan(source):
    if isinstance(source, dict) and isinstance(source.get("repository"), str) and source["repository"].startswith("file:"):
        return {"transport": "existing_local_git", "explicit_remote_fetch_required": False}
    try:
        identity = source_identity(source)
    except ValueError:
        return {"transport": "unsupported", "network_attempted": False}
    return {"transport": "github_https_shallow_git_v1", "source": identity,
            "cache_key": digest(identity), "explicit_remote_fetch_required": True,
            "snapshot_scope": "whole fixed repository snapshot may include unselected/hold objects",
            "exposure": "private object cache only; no checkout, execution or automatic reading; only selected bound items can be admitted",
            "real_upstream_acceptance": "see_instance_receipt"}


class GitHTTPSFetcher:
    """Existing system Git; clean environment/config, no prompts or redirects.

The child-only file size ceiling bounds individual transfer files. Aggregate
compressed/expanded limits are checked before cache publication. No retry here.
"""
    def __init__(self, runner=None):
        self.runner = runner

    def __call__(self, source, snapshot, *, budget=None):
        source = source_identity(source)
        budget = budget or SourceBudget.plan(snapshot.cache.parent)
        executable = shutil.which("git", path=os.defpath)
        if not executable:
            raise RemoteFetchError("missing_dependency", "existing system Git is required; nothing installed")
        args = [executable, "--no-optional-locks", "--no-replace-objects", "--git-dir=" + str(snapshot.cache),
                "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
                "-c", "http.followRedirects=false", "-c", "http.sslVerify=true", "-c", "http.proxy=",
                "-c", f"http.lowSpeedLimit={FETCH_LOW_SPEED_BYTES_PER_SECOND}", "-c", f"http.lowSpeedTime={FETCH_LOW_SPEED_SECONDS}",
                "-c", "credential.helper=", "-c", "credential.interactive=false",
                "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
                "-c", "fetch.fsckObjects=true", "-c", "transfer.fsckObjects=true", "-c", "fetch.unpackLimit=0", "-c", "pack.writeReverseIndex=false",
                "fetch", "--quiet", "--depth=1", "--no-tags", "--no-write-fetch-head",
                "--recurse-submodules=no", "--no-auto-maintenance", source["repository"], source["commit"]]
        # POSIX is already a framework requirement. Limits affect only this child,
        # never global settings or the long-running MCP process. No shell is used.
        worker = ("import os,resource,sys; "
                  f"resource.setrlimit(resource.RLIMIT_FSIZE,({budget.snapshot_bytes},{budget.snapshot_bytes})); "
                  "resource.setrlimit(resource.RLIMIT_CORE,(0,0)); os.execv(sys.argv[1],sys.argv[1:])")
        command = [sys.executable, "-I", "-B", "-c", worker, *args]
        environment = {**snapshot.environment, "GIT_ASKPASS": os.devnull, "SSH_ASKPASS": os.devnull,
                       "GIT_CONFIG_COUNT": "0", "LC_ALL": "C"}
        try:
            with tempfile.NamedTemporaryFile(prefix='.ach-fetch-stderr-', dir=snapshot.cache.parent) as errors:
                result = (self.runner or _run_fetch)(command, env=environment, cwd=snapshot.cache,
                    stdout=subprocess.DEVNULL, stderr=errors, timeout=FETCH_TIMEOUT_SECONDS, check=False, guard=budget.check)
                errors.seek(0, 2); size = errors.tell(); errors.seek(max(0, size-32768))
                message = errors.read().decode("utf-8", errors="replace")
        except subprocess.TimeoutExpired:
            raise RemoteFetchError("network_unavailable", "fixed source transfer timed out; no automatic retry",
                                   diagnostic={'category': 'transfer_timeout', 'budget': budget.receipt()}) from None
        except (OSError, CapacityError) as error:
            raise _io_error(error, budget) from None
        if result.returncode == 0:
            return {'git_exit_code': 0, 'budget': budget.receipt()}
        diagnostic = {'git_exit_code': result.returncode, 'budget': budget.receipt()}
        lower = message.lower()
        if 'file too large' in lower or 'file size limit exceeded' in lower or result.returncode == -signal.SIGXFSZ:
            raise RemoteFetchError('capacity_exceeded', 'Git transfer exceeded child file limit; no automatic retry',
                                   diagnostic={**diagnostic, 'category': 'child_file_bytes'})
        if 'no space left on device' in lower or 'disk quota exceeded' in lower:
            raise RemoteFetchError('disk_insufficient', 'Git transfer exhausted filesystem space or quota; no automatic retry',
                                   diagnostic={**diagnostic, 'category': 'filesystem_space_or_quota'})
        # Retain only a status, never raw server stderr, URLs or credential text.
        match = re.search(r"(?:returned error:|HTTP(?:/[0-9.]+)?(?: error| status)?[: ]+)\s*(401|403|404|429|5[0-9]{2})\b", message)
        code = int(match[1]) if match else None
        if code in {401, 403, 429}:
            raise RemoteFetchError("access_denied", "HTTP refusal: stopped for operator review; no account, protocol or mirror fallback",
                                   http_status=code, stopped=True, diagnostic=diagnostic)
        if any(text in message.lower() for text in ("authentication failed", "could not read username", "terminal prompts disabled")):
            raise RemoteFetchError("access_denied", "authentication unavailable: stopped; no credential fallback or inferred HTTP status",
                                   stopped=True, diagnostic=diagnostic)
        if "redirect" in message.lower():
            raise RemoteFetchError("redirect_refused", "redirect refused; no alternate destination attempted", stopped=True, diagnostic=diagnostic)
        network = any(text in lower for text in ('could not resolve', 'failed to connect', 'could not connect',
                      'ssl certificate', 'certificate verify', 'rpc failed', 'early eof', 'unexpected disconnect',
                      'timed out', 'operation too slow'))
        status = 'source_missing' if code == 404 else 'network_unavailable' if network or code else 'transport_failed'
        raise RemoteFetchError(status, 'fixed source fetch failed; no automatic retry', http_status=code, diagnostic=diagnostic)


class SharedRemoteSnapshot:
    """Caller holds the library admission lock across acquisition and admission."""
    def __init__(self, sources, source, *, transport=None):
        self.source = source_identity(source)
        self.key = digest(self.source)
        self.sources = Path(sources)
        self.base = safe_path(self.sources, self.sources / self.key)
        self.cache = safe_path(self.sources, self.base / "snapshot.git")
        self.transport = transport or GitHTTPSFetcher()

    @staticmethod
    def _object_files(snapshot):
        objects = safe_path(snapshot.cache, snapshot.cache / "objects")
        found, total = [], 0
        def walk_error(error):
            raise error
        for directory, dirs, names in os.walk(objects, followlinks=False, onerror=walk_error):
            for name in dirs:
                safe_path(objects, Path(directory) / name)
            for name in sorted(names):
                rel = (Path(directory) / name).relative_to(objects).as_posix()
                if not (re.fullmatch(r"[0-9a-f]{2}/[0-9a-f]{38}", rel) or re.fullmatch(r"pack/pack-[0-9a-f]{40}\.(pack|idx)", rel)):
                    raise ValueError("unexpected Git object store file; alternates/promisors unsupported")
                if len(found) >= MAX_OBJECTS:
                    raise ValueError("Git object file limit exceeded")
                entry = _stream_identity(objects, rel, MAX_SNAPSHOT_BYTES-total); total += entry['bytes']
                found.append(entry)
        shallow = snapshot.cache / "shallow"
        if shallow.exists() or shallow.is_symlink():
            raw, mode = read_regular(snapshot.cache, "shallow", 1000)
            if raw != (snapshot.commit + "\n").encode():
                raise ValueError("unexpected shallow boundary")
            found.append({"path": "shallow", "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(), "mode": mode})
        return sorted(found, key=lambda x: x["path"])

    @staticmethod
    def _index(snapshot):
        root = snapshot.root_tree()
        raw = snapshot._git("ls-tree", "-r", "-t", "-z", "--full-tree", root)
        if len(raw) > MAX_BYTES:
            raise ValueError("tree index byte limit exceeded")
        return root, [{"path": path, "mode": mode, "type": kind, "oid": oid}
                      for path, mode, kind, oid in SharedRemoteSnapshot._decode_index(raw)]

    @staticmethod
    @lru_cache(maxsize=1)
    def _decode_index(raw):
        # Only memoize pure parsing. Each read still hashes the pack and asks Git for the complete tree.
        entries = []
        for record in raw.split(b"\0"):
            if not record:
                continue
            header, path = record.split(b"\t", 1); mode, kind, oid = header.decode("ascii").split()
            path = relative_path(path.decode("utf-8"))
            if (mode, kind) not in {("040000", "tree"), ("100644", "blob"), ("100755", "blob"),
                                  ("120000", "blob"), ("160000", "commit")} or not re.fullmatch("[0-9a-f]{40}", oid):
                raise ValueError("invalid tree index identity")
            entries.append((path, mode, kind, oid))
            if len(entries) > MAX_TREE_ENTRIES:
                raise ValueError("tree index entry limit exceeded")
        if len({e[0] for e in entries}) != len(entries):
            raise ValueError("duplicate source path")
        return tuple(entries)

    @staticmethod
    def _verify_transfer(snapshot):
        objects = SharedRemoteSnapshot._object_files(snapshot)
        stats = snapshot._git("cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype) %(objectsize)").splitlines()
        total = 0
        if len(stats) > MAX_OBJECTS:
            raise CapacityError('capacity_exceeded', 'expanded_object_count')
        for line in stats:
            oid, kind, size = line.decode("ascii").split(); size = int(size)
            if not re.fullmatch("[0-9a-f]{40}", oid) or kind not in {"commit", "tree", "blob"} or size < 0:
                raise ValueError("unsupported Git object")
            if size > MAX_SOURCE_OBJECT_BYTES:
                raise CapacityError('capacity_exceeded', 'single_source_object_bytes')
            total += size
            if total > MAX_EXPANDED_BYTES:
                raise CapacityError('capacity_exceeded', 'expanded_snapshot_bytes')
        snapshot._git("fsck", "--strict", "--no-reflogs", "--no-dangling", snapshot.commit)
        root, entries = SharedRemoteSnapshot._index(snapshot)
        return objects, root, entries, {"objects": len(stats), "expanded_bytes": total}

    def _ready(self):
        snapshot = LocalGitSnapshot(self.cache, self.source["commit"])
        raw, _ = read_regular(self.cache, "ach-snapshot.json", MAX_BYTES)
        record = json.loads(raw)
        if not isinstance(record, dict) or record.get("source") != self.source or record.get("cache_key") != self.key or record.get("schema") != "ach.remote-snapshot/1":
            raise ValueError("snapshot origin identity mismatch")
        if record["object_files"] != self._object_files(snapshot):
            raise ValueError("snapshot object store changed or incomplete; overwrite/refetch refused")
        root, entries = self._index(snapshot)
        if (root, entries) != (record["root_tree"], record["tree_index"]):
            raise ValueError("snapshot tree index changed")
        return snapshot, {"status": "cached", "source": self.source, "cache_key": self.key,
                          "network_attempted": False, "shared_snapshot": True, "tree_entries": len(entries),
                          "root_tree": root, "exposure": "selected verified projections only"}

    def acquire(self, *, allow_fetch=False):
        if type(allow_fetch) is not bool:
            raise ValueError("explicit fetch_remote boolean required")
        stopped = safe_path(self.sources, self.base / "stopped.json")
        if stopped.exists():
            raw, _ = read_regular(self.base, "stopped.json"); saved = json.loads(raw)
            raise RemoteFetchError(saved["status"], "previous refusal remains stopped for operator review",
                                   http_status=saved.get("http_status"), stopped=True)
        if self.cache.exists():
            try:
                return self._ready()
            except (OSError, ValueError, KeyError) as error:
                raise RemoteFetchError("cache_invalid", "existing snapshot invalid; retained without overwrite or refetch") from error
        if not allow_fetch:
            raise RemoteFetchError("needs_explicit_fetch", "selected remote snapshot absent; explicitly request fetch_remote=true only after user-approved source acquisition")
        self.sources.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.base.mkdir(mode=0o700, exist_ok=True)
        transfers = safe_path(self.sources, self.base / "transfers"); transfers.mkdir(mode=0o700, exist_ok=True)
        budget = None
        try:
            budget = SourceBudget.plan(self.sources)
            with tempfile.TemporaryDirectory(prefix="attempt-", dir=transfers) as temporary:
                staging = Path(temporary) / "snapshot.git"
                snapshot = LocalGitSnapshot(staging, self.source["commit"])
                snapshot._git("init", "--bare", "--template=", str(staging))
                transport_receipt = (self.transport(dict(self.source), snapshot, budget=budget)
                                     if isinstance(self.transport, GitHTTPSFetcher) else self.transport(dict(self.source), snapshot))
                budget.check()
                objects, root, entries, stats = self._verify_transfer(snapshot)
                record = {"schema": "ach.remote-snapshot/1", "source": self.source, "cache_key": self.key,
                          "root_tree": root, "object_files": objects, "tree_index": entries, "object_stats": stats,
                          "transport": "github_https_shallow_git_v1", "unselected_objects_may_be_retained": True,
                          "checkout_performed": False, "source_executed": False,
                          "capacity_budget": budget.receipt(), 'transport_diagnostic': transport_receipt}
                encoded = (json.dumps(record, sort_keys=True)+"\n").encode()
                if len(encoded) > MAX_BYTES:
                    raise ValueError("snapshot receipt capacity exceeded")
                write_once(staging, "ach-snapshot.json", encoded)
                budget.check()
                safe_path(self.sources, self.cache)
                if self.cache.exists():
                    raise ValueError("snapshot appeared during acquisition; overwrite refused")
                os.rename(staging, self.cache)
            ready, result = self._ready()
            return ready, {**result, "status": "fetched", "transport_invoked": True,
                           "network_attempted": isinstance(self.transport, GitHTTPSFetcher),
                           "capacity_budget": budget.receipt(), 'transport_diagnostic': transport_receipt}
        except RemoteFetchError as error:
            _json(self.base / ("stopped.json" if error.stopped else "last-failure.json"), error.receipt())
            raise
        except (CapacityError, OSError) as error:
            failure = _io_error(error, budget)
            _json(self.base / 'last-failure.json', failure.receipt())
            raise failure from error
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
            failure = RemoteFetchError("source_integrity_failure", "incomplete, changed or unsupported snapshot; no admission or automatic retry")
            _json(self.base / "last-failure.json", failure.receipt())
            raise failure from error
