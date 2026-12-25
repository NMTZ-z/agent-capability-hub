"""Local-only Git object acquisition. No source config, checkout or execution."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import selectors
import stat
import subprocess
import time

MAX_FILES = 1000
MAX_BYTES = 8_000_000
MAX_OBJECT_BYTES = 128_000_000
MAX_TREE_OUTPUT_BYTES = 64 * 1024**2
GIT_COMMAND_TIMEOUT = 30


class FileUnlinkedDuringRead(ValueError):
    """An opened file was removed while a concurrent replacement occurred."""


def safe_path(root, path):
    root, path = Path(root), Path(path)
    if not path.is_relative_to(root):
        raise ValueError("path outside selected root")
    for current in (path, *path.parents):
        if current.is_symlink():
            raise ValueError("symlink path refused")
        if current == root:
            break
    return path


def observe_path(path):
    """An lstat signature without following the final path component."""
    try:
        value = path.lstat()
    except FileNotFoundError:
        return None
    return _signature(value)


def _signature(value):
    return (value.st_dev, value.st_ino, value.st_mode, value.st_nlink,
            value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def observe_tree(directory):
    """Observe each directory entry once without following symlinks or rereading bodies."""
    root = observe_path(Path(directory))
    observed = {"": root}
    if root is None:
        return observed
    if not stat.S_ISDIR(root[2]):
        raise ValueError("regular observation directory required")

    def scan(parent, prefix):
        with os.scandir(parent) as entries:
            for entry in entries:
                value = entry.stat(follow_symlinks=False)
                relative = prefix + entry.name
                observed[relative] = _signature(value)
                if len(observed) > 100_000:
                    raise ValueError("verification observation capacity exceeded")
                if stat.S_ISDIR(value.st_mode):
                    scan(entry.path, relative + "/")

    scan(directory, "")
    return observed


_CONTROL = re.compile(r"[\x00-\x1f]")


def relative_path(value):
    if (not isinstance(value, str) or not value or "\\" in value
            or _CONTROL.search(value)
            or any(p in {"", ".", ".."} for p in value.split("/")) or value.startswith("/")):
        raise ValueError("unsafe relative source path")
    return value


def read_regular(root, relative, limit=MAX_BYTES):
    """Read bytes and mode from the same no-follow descriptor."""
    relative_path(relative)
    descriptors = []
    try:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        descriptors.append(os.open(root, flags))
        parts = relative.split("/")
        for part in parts[:-1]:
            descriptors.append(os.open(part, flags, dir_fd=descriptors[-1]))
        descriptor = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                             dir_fd=descriptors[-1])
        with os.fdopen(descriptor, "rb") as stream:
            before = os.fstat(stream.fileno())
            if stat.S_ISREG(before.st_mode) and before.st_nlink == 0:
                raise FileUnlinkedDuringRead("opened file was unlinked during read")
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise ValueError("only regular non-hardlinked files are supported")
            if before.st_size > limit:
                raise ValueError("file capacity exceeded")
            raw = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            if len(raw) > limit or (before.st_size, before.st_mtime_ns, before.st_mode) != (
                    after.st_size, after.st_mtime_ns, after.st_mode):
                raise ValueError("file changed during read")
            mode = "100755" if before.st_mode & 0o111 else "100644"
            return raw, mode
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)


def inspect_files(root):
    """Inspect the actual regular files, including retained opaque attachments."""
    root = Path(root)
    if root.is_symlink() or not root.is_dir():
        raise ValueError("missing regular package directory")
    files, contents, total, entries = [], {}, 0, 0
    def walk_error(error):
        raise error
    for directory, dirs, names in os.walk(root, followlinks=False, onerror=walk_error):
        dirs.sort(); names.sort()
        entries += len(dirs) + len(names)
        if entries > MAX_FILES * 4:
            raise ValueError("package entry capacity exceeded")
        for name in dirs:
            item = Path(directory) / name
            relative_path(item.relative_to(root).as_posix())
            if item.is_symlink():
                raise ValueError("directory symlink refused")
        for name in names:
            path = (Path(directory) / name).relative_to(root).as_posix()
            if len(files) >= MAX_FILES:
                raise ValueError("package file capacity exceeded")
            raw, mode = read_regular(root, path, MAX_BYTES - total)
            total += len(raw)
            files.append({"path": path, "mode": mode, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
            contents[path] = raw
    return sorted(files, key=lambda f: f["path"]), contents


def write_once(root, relative, raw, mode="100644"):
    """Resume exact files; never overwrite different bytes or modes."""
    relative_path(relative)
    path = safe_path(root, Path(root) / relative)
    safe_path(root, path.parent).mkdir(parents=True, exist_ok=True)
    # Recoverable private transfer slot, outside the inventory being published.
    # A crash before publication leaves only this slot; after link publication,
    # removing its extra hardlink restores the final file's regular-file invariant.
    slots = safe_path(Path(root).parent, Path(root).parent / ".ach-transfers")
    slots.mkdir(exist_ok=True)
    token = hashlib.sha256((str(Path(root).name) + "/" + relative).encode()).hexdigest()
    temporary = safe_path(slots, slots / token)
    if temporary.exists():
        if not stat.S_ISREG(temporary.lstat().st_mode):
            raise ValueError("invalid transfer slot")
        if temporary.stat().st_nlink != 1:
            if not path.exists() or not os.path.samestat(temporary.stat(), path.stat()):
                raise ValueError("unexpected transfer hardlink")
        temporary.unlink()
    if path.exists():
        actual, actual_mode = read_regular(root, relative, max(MAX_BYTES, len(raw)))
        if actual != raw or actual_mode != mode:
            raise ValueError("existing content differs; overwrite refused")
        try:
            slots.rmdir()
        except OSError:
            pass
        return False
    with open(temporary, "xb") as stream:
        try:
            stream.write(raw); stream.flush(); os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o755 if mode == "100755" else 0o644)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
    try:
        safe_path(root, path)
        # link provides exclusive publication without overwriting a racing file.
        os.link(temporary, path, follow_symlinks=False)
    finally:
        temporary.unlink(missing_ok=True)
        # Other interrupted transfers may remain for their own subsequent resume.
        try:
            slots.rmdir()
        except OSError:
            pass
    return True


class LocalGitSnapshot:
    """Own bare cache fed only object bytes from an explicitly selected local repo."""
    def __init__(self, cache, commit):
        if not isinstance(commit, str) or not re.fullmatch("[0-9a-f]{40}", commit):
            raise ValueError("fixed commit required")
        self.cache, self.commit = Path(cache), commit
        self.environment = {"PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1",
                            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
                            "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}

    def _git(self, *args):
        command = self._command(*args)
        result = subprocess.run(command, env=self.environment, capture_output=True,
                                timeout=GIT_COMMAND_TIMEOUT)
        if result.returncode:
            raise ValueError("local Git object operation failed: " + args[0])
        return result.stdout

    def _command(self, *args):
        return ["git", "--no-optional-locks", "--no-replace-objects", "--git-dir=" + str(self.cache),
                "-c", "protocol.allow=never", "-c", "core.hooksPath=" + os.devnull,
                "-c", "core.fsmonitor=false", "-c", "core.attributesFile=" + os.devnull, *args]

    def _git_bounded(self, *args, max_output_bytes=MAX_TREE_OUTPUT_BYTES):
        """Read one Git metadata response with a hard byte cap and command deadline."""
        if type(max_output_bytes) is not int or max_output_bytes < 1:
            raise ValueError("positive bounded Git output limit required")
        command = self._command(*args)
        process = subprocess.Popen(command, env=self.environment, stdout=subprocess.PIPE,
                                   stderr=subprocess.DEVNULL)
        selector = selectors.DefaultSelector()
        output = bytearray()
        deadline = time.monotonic() + GIT_COMMAND_TIMEOUT
        try:
            os.set_blocking(process.stdout.fileno(), False)
            selector.register(process.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise subprocess.TimeoutExpired(command, GIT_COMMAND_TIMEOUT)
                chunk = os.read(process.stdout.fileno(), min(65536, max_output_bytes - len(output) + 1))
                if not chunk:
                    break
                if len(output) + len(chunk) > max_output_bytes:
                    raise ValueError("Git tree inventory output limit exceeded")
                output.extend(chunk)
            remaining = deadline - time.monotonic()
            returncode = process.wait(timeout=max(0, remaining))
            if returncode:
                raise ValueError("local Git object operation failed: " + args[0])
            return bytes(output)
        except BaseException:
            if process.poll() is None:
                process.kill()
            process.wait()
            raise
        finally:
            selector.close()
            process.stdout.close()

    def package_inventory(self, oid, *, max_output_bytes=MAX_TREE_OUTPUT_BYTES):
        return self._git_bounded("ls-tree", "-r", "-z", "-l", oid,
                                 max_output_bytes=max_output_bytes)

    def acquire(self, repository):
        repository = Path(repository)
        if not repository.is_absolute() or repository.resolve() != repository or not repository.is_dir():
            raise ValueError("canonical local repository directory required")
        git_dir = repository / ".git" if (repository / ".git").exists() else repository
        objects = safe_path(repository, git_dir / "objects")
        if not objects.is_dir() or (objects / "info/alternates").exists():
            raise ValueError("object store missing or external alternates unsupported")
        self.cache.mkdir(parents=True, exist_ok=True)
        if not (self.cache / "HEAD").exists():
            self._git("init", "--bare", "--template=", str(self.cache))
        copied, reused, total, count = 0, 0, 0, 0
        def walk_error(error):
            raise error
        for directory, dirs, names in os.walk(objects, followlinks=False, onerror=walk_error):
            for name in dirs:
                if (Path(directory) / name).is_symlink():
                    raise ValueError("object directory link refused")
            for name in sorted(names):
                rel = (Path(directory) / name).relative_to(objects).as_posix()
                if name.endswith(".promisor"):
                    raise ValueError("partial clone objects unsupported; no lazy fetching")
                if not (re.fullmatch(r"[0-9a-f]{2}/[0-9a-f]{38}", rel)
                        or re.fullmatch(r"pack/pack-[0-9a-f]{40}\.(pack|idx)", rel)):
                    continue
                count += 1
                if count > 20000:
                    raise ValueError("Git object count capacity exceeded")
                raw, _ = read_regular(objects, rel, MAX_OBJECT_BYTES - total)
                total += len(raw)
                created = write_once(self.cache, "objects/" + rel, raw)
                copied += created; reused += not created
        self.root_tree()
        return {"copied_objects": copied, "reused_objects": reused, "source_commit": self.commit}

    def object(self, oid, kind, limit=MAX_BYTES):
        if not re.fullmatch("[0-9a-f]{40}", oid):
            raise ValueError("invalid Git object identity")
        size = int(self._git("cat-file", "-s", oid).strip())
        if size > limit:
            raise ValueError("Git object capacity exceeded")
        raw = self._git("cat-file", kind, oid)
        actual = hashlib.sha1(kind.encode() + b" " + str(len(raw)).encode() + b"\0" + raw).hexdigest()
        if actual != oid or len(raw) != size:
            raise ValueError("Git object hash mismatch")
        return raw

    def root_tree(self):
        header = self.object(self.commit, "commit", 1_000_000).split(b"\n", 1)[0]
        if not re.fullmatch(b"tree [0-9a-f]{40}", header):
            raise ValueError("commit tree missing")
        return header[5:].decode()

    def tree(self, oid):
        raw, entries, offset = self.object(oid, "tree"), [], 0
        while offset < len(raw):
            space = raw.index(b" ", offset); end = raw.index(b"\0", space)
            mode, name = raw[offset:space].decode(), raw[space + 1:end].decode("utf-8")
            relative_path(name)
            if "/" in name or end + 21 > len(raw):
                raise ValueError("invalid tree entry")
            entries.append((name, mode, raw[end + 1:end + 21].hex())); offset = end + 21
        if len({e[0] for e in entries}) != len(entries):
            raise ValueError("duplicate tree entry")
        return entries

    def package(self, package_id):
        parts = relative_path(package_id).split("/")
        if len(parts) != 2 or parts[0] not in {"skills", "experts"}:
            raise ValueError("typed package ID required")
        oid = self.root_tree()
        for part in parts:
            found = [e for e in self.tree(oid) if e[0] == part]
            if len(found) != 1 or found[0][1] != "40000":
                raise ValueError("package directory missing or unsupported")
            oid = found[0][2]
        package_tree, files, contents, total = oid, [], {}, 0
        def walk(tree, prefix="", depth=0):
            nonlocal total
            if depth > 20:
                raise ValueError("source tree depth exceeded")
            for name, mode, child in self.tree(tree):
                path = prefix + name
                if mode == "40000":
                    walk(child, path + "/", depth + 1); continue
                if mode not in {"100644", "100755"}:
                    raise ValueError("source links and submodules unsupported")
                if len(files) >= MAX_FILES:
                    raise ValueError("source file capacity exceeded")
                raw = self.object(child, "blob", MAX_BYTES - total); total += len(raw)
                if raw.startswith(b"version https://git-lfs.github.com/spec/v1\n"):
                    raise ValueError("LFS pointer needs explicit future support; no fetching")
                files.append({"path": path, "mode": mode, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
                contents[path] = raw
        walk(oid)
        return {"source": {"commit": self.commit, "tree_oid": package_tree},
                "complete_files": sorted(files, key=lambda f: f["path"]), "contents": contents}


class LocalGitSnapshotQueryView:
    """Per-query cache of hash-verified commit/tree metadata, never blob bodies."""

    def __init__(self, snapshot, *, verified_root_tree=None):
        self._snapshot = snapshot
        self.cache, self.commit = snapshot.cache, snapshot.commit
        if verified_root_tree is not None and not re.fullmatch(r"[0-9a-f]{40}", verified_root_tree):
            raise ValueError("verified root tree identity required")
        self._root_tree = verified_root_tree
        self._root_tree_loaded = verified_root_tree is not None
        self._trees = {}
        self._inventories = None

    def root_tree(self):
        if not self._root_tree_loaded:
            self._root_tree = self._snapshot.root_tree()
            self._root_tree_loaded = True
        return self._root_tree

    def tree(self, oid):
        if oid not in self._trees:
            self._trees[oid] = tuple(self._snapshot.tree(oid))
        return list(self._trees[oid])

    def package_inventory(self, oid, *, max_output_bytes=MAX_TREE_OUTPUT_BYTES):
        if type(max_output_bytes) is not int or max_output_bytes < 1:
            raise ValueError("positive bounded Git output limit required")
        if self._inventories is None:
            try:
                raw = self._snapshot._git_bounded(
                    "ls-tree", "-r", "-t", "-z", "-l", self.root_tree(), "--", "skills", "experts",
                    max_output_bytes=MAX_TREE_OUTPUT_BYTES)
            except ValueError as error:
                if str(error) != "Git tree inventory output limit exceeded":
                    raise
                # A whole source may exceed the cap while its individual packages fit.
                self._inventories = {}
            else:
                trees, inventories = {}, {}
                for record in raw.split(b"\0"):
                    if not record:
                        continue
                    header, path = record.split(b"\t", 1)
                    _, kind, child, _ = header.split()
                    parts = path.split(b"/", 2)
                    if len(parts) < 2 or parts[0] not in {b"skills", b"experts"}:
                        continue
                    package = tuple(parts[:2])
                    if len(parts) == 2 and kind == b"tree":
                        trees[package] = child.decode("ascii")
                    elif len(parts) == 3 and kind != b"tree":
                        inventories.setdefault(package, []).append(header + b"\t" + parts[2] + b"\0")
                self._inventories = {tree: b"".join(inventories.get(package, []))
                                     for package, tree in trees.items()}
        raw = self._inventories.get(oid)
        if raw is None:
            return self._snapshot.package_inventory(oid, max_output_bytes=max_output_bytes)
        if len(raw) > max_output_bytes:
            raise ValueError("Git tree inventory output limit exceeded")
        return raw
