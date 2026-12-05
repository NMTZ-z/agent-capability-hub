"""Prepare isolated V2 source snapshots for review; never enable them."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import subprocess

from .local_git_source import MAX_OBJECT_BYTES, LocalGitSnapshot, read_regular, safe_path
from .maintainer_results import digest
from .remote_git_source import RemoteFetchError, SharedRemoteSnapshot, source_identity
from .review_catalog import is_review_choice
from .reviewed_library import ReviewedLibrary, _json, _component
from .review_package_source import preview_package


SCHEMA = "ach.review-choice-source-update/1"
MAX_TREE_ENTRIES = 100_000
MAX_PAGE_SIZE = 100
_DEPENDENCY_FILES = {
    "requirements.txt", "setup.py", "setup.cfg", "pyproject.toml", "pipfile",
    "pipfile.lock", "poetry.lock", "uv.lock", "pdm.lock", "environment.yml",
    "environment.yaml", "package.json", "package-lock.json", "npm-shrinkwrap.json",
    "yarn.lock", "pnpm-lock.yaml", "cargo.toml", "cargo.lock", "go.mod", "go.sum",
}


def _is_license_file(path):
    name = path.rsplit("/", 1)[-1].casefold()
    return name == "license" or name.startswith(("license.", "licence", "copying", "notice"))


def _is_dependency_file(path):
    name = path.rsplit("/", 1)[-1].casefold()
    return name in _DEPENDENCY_FILES or (name.startswith("requirements-") and name.endswith(".txt"))


class ReviewChoiceSourceUpdates:
    """Create review-only V2 snapshots beside a ReviewChoice library."""

    def __init__(self, library):
        for name in ("base", "root", "_load", "_job", "_read_json", "_safe", "source_transport"):
            if not hasattr(library, name):
                raise TypeError("a ReviewChoiceLibrary instance is required")
        self.library = library
        self.base = safe_path(library.base, library.base / "source-updates")

    @staticmethod
    def _local_identity(snapshot):
        objects = safe_path(snapshot.cache, snapshot.cache / "objects")
        if objects.is_symlink() or not objects.is_dir():
            raise ValueError("local Git object store missing")
        inventory, total, count = [], 0, 0

        def walk_error(error):
            raise error

        for directory, dirs, names in os.walk(objects, followlinks=False, onerror=walk_error):
            for name in dirs:
                safe_path(objects, Path(directory) / name)
            for name in sorted(names):
                path = Path(directory) / name
                safe_path(objects, path)
                relative = path.relative_to(objects).as_posix()
                if not (re.fullmatch(r"[0-9a-f]{2}/[0-9a-f]{38}", relative)
                        or re.fullmatch(r"pack/pack-[0-9a-f]{40}\.(pack|idx)", relative)):
                    raise ValueError("unexpected local Git object store file")
                count += 1
                if count > 20_000:
                    raise ValueError("local Git object count capacity exceeded")
                raw, mode = read_regular(objects, relative, MAX_OBJECT_BYTES - total)
                total += len(raw)
                inventory.append((relative, len(raw), hashlib.sha256(raw).hexdigest(), mode))
        root_tree = snapshot.root_tree()
        snapshot._git("fsck", "--strict", "--no-reflogs", "--no-dangling", snapshot.commit)
        return {"commit": snapshot.commit, "root_tree": root_tree,
                "object_inventory_digest": digest(inventory), "object_count": len(inventory)}

    @staticmethod
    def _tree_inventory(snapshot):
        root_tree = snapshot.root_tree()
        root_entries = {name: (mode, oid) for name, mode, oid in snapshot.tree(root_tree)}
        packages, file_maps, unsupported_by_package, count = {}, {}, {}, 0

        def walk(tree_oid, prefix, output, unsupported, depth=0):
            nonlocal count
            if depth > 20:
                raise ValueError("source package tree depth exceeded")
            for name, mode, oid in snapshot.tree(tree_oid):
                count += 1
                if count > MAX_TREE_ENTRIES:
                    raise ValueError("source update tree entry capacity exceeded")
                path = f"{prefix}/{name}" if prefix else name
                if mode == "40000":
                    walk(oid, path, output, unsupported, depth + 1)
                elif mode in {"100644", "100755"}:
                    output[path] = {"mode": mode, "blob_oid": oid}
                else:
                    unsupported.append({"path": path, "mode": mode, "oid": oid})

        for category in ("skills", "experts"):
            entry = root_entries.get(category)
            if entry is None:
                continue
            mode, category_tree = entry
            if mode != "40000":
                raise ValueError("source package root is not a directory: " + category)
            for name, package_mode, package_tree in snapshot.tree(category_tree):
                _component(name)
                package_id = category + "/" + name
                files = {}
                unsupported = []
                if package_mode == "40000":
                    walk(package_tree, "", files, unsupported)
                else:
                    unsupported.append({"path": "", "mode": package_mode, "oid": package_tree})
                packages[package_id] = {"oid": package_tree, "mode": package_mode}
                file_maps[package_id] = files
                unsupported_by_package[package_id] = unsupported
        return root_tree, packages, file_maps, unsupported_by_package

    def _update_root(self, update_id):
        if not isinstance(update_id, str) or re.fullmatch(r"[0-9a-f]{64}", update_id) is None:
            raise ValueError("invalid source update ID")
        return safe_path(self.base, self.base / update_id)

    def _record_path(self, update_id):
        return safe_path(self._update_root(update_id), self._update_root(update_id) / "record.json")

    def _read_record(self, update_id):
        path = self._record_path(update_id)
        if not path.exists():
            raise ValueError("source update not found")
        value = self.library._read_json(path)
        if (not isinstance(value, dict) or value.get("schema") != SCHEMA
                or value.get("update_id") != update_id):
            raise ValueError("source update receipt mismatch")
        return value

    @staticmethod
    def _summary(record):
        summary = {key: record[key] for key in (
            "update_id", "job_id", "state", "source", "v1", "v2", "counts",
            "candidate_root", "approved", "enabled", "old_review_inherited",
            "network_attempted", "last_failure",
        ) if key in record}
        if record.get("attempts"):
            summary["last_attempt"] = record["attempts"][-1]
        return summary

    @staticmethod
    def _identity_map(source_identity_value):
        if source_identity_value["repository"].startswith("file:"):
            return "local"
        source_identity(source_identity_value)
        return "remote"

    def _load_snapshot(self, source, job_id, side, update_root, *, local_repository=None,
                       fetch_remote=False):
        kind = self._identity_map(source)
        if kind == "local":
            if fetch_remote:
                raise ValueError("local Git source does not support fetch_remote")
            if side == "v1":
                snapshot = LocalGitSnapshot(self.library._safe(self.library._job(job_id) / "source.git"),
                                            source["commit"])
            else:
                if local_repository is None:
                    raise ValueError("explicit canonical local_repository required for V2")
                repository = Path(local_repository)
                if (not repository.is_absolute() or repository.resolve() != repository
                        or repository.as_uri() != source["repository"]):
                    raise ValueError("local_repository must match the selected source identity")
                if (repository == self.library.root or repository in self.library.root.parents
                        or self.library.root in repository.parents):
                    raise ValueError("source and managed data root must be separate")
                cache = safe_path(update_root, update_root / "snapshot-v2.git")
                snapshot = LocalGitSnapshot(cache, source["commit"])
                snapshot.acquire(repository)
            return snapshot, self._local_identity(snapshot), None, None

        if local_repository is not None:
            raise ValueError("local_repository is only supported for a selected file: source")
        if side == "v1":
            sources = self.library._safe(self.library.base / "sources")
        else:
            sources = safe_path(update_root, update_root / "v2-sources")
        manager = SharedRemoteSnapshot(sources, source, transport=self.library.source_transport)
        snapshot, receipt = manager.acquire(allow_fetch=fetch_remote if side == "v2" else False)
        identity = {"commit": snapshot.commit, "root_tree": receipt["root_tree"],
                    "tree_entries": receipt["tree_entries"]}
        return snapshot, identity, manager, receipt

    def _recheck_snapshot(self, source, job_id, side, update_root, expected):
        try:
            kind = self._identity_map(source)
            if kind == "local":
                cache = (self.library._job(job_id) / "source.git" if side == "v1"
                         else update_root / "snapshot-v2.git")
                current = self._local_identity(LocalGitSnapshot(self.library._safe(cache), source["commit"]))
            else:
                sources = (self.library.base / "sources" if side == "v1"
                           else update_root / "v2-sources")
                manager = SharedRemoteSnapshot(self.library._safe(sources), source,
                                               transport=self.library.source_transport)
                snapshot, receipt = manager.acquire(allow_fetch=False)
                current = {"commit": snapshot.commit, "root_tree": receipt["root_tree"],
                           "tree_entries": receipt["tree_entries"]}
        except (OSError, RemoteFetchError, ValueError, KeyError) as error:
            raise ValueError("source changed during update preparation") from error
        if current != expected:
            raise ValueError("source changed during update preparation")

    @staticmethod
    def _metadata_evidence(before, after, predicate, *, incomplete=False):
        old = {path: value for path, value in before.items() if predicate(path)}
        new = {path: value for path, value in after.items() if predicate(path)}
        if incomplete:
            return {"state": "unknown", "basis": "unsupported Git entries prevent a complete file inventory",
                    "files": []}
        if not old and not new:
            return {"state": "unknown", "basis": "no recognized metadata files", "files": []}
        files = []
        for path in sorted(set(old) | set(new)):
            old_file, new_file = old.get(path), new.get(path)
            change = ("added" if old_file is None else "deleted" if new_file is None
                      else "unchanged" if old_file == new_file else "modified")
            files.append({"path": path, "change": change,
                          "v1_blob_oid": old_file["blob_oid"] if old_file else None,
                          "v2_blob_oid": new_file["blob_oid"] if new_file else None,
                          "v1_mode": old_file["mode"] if old_file else None,
                          "v2_mode": new_file["mode"] if new_file else None})
        return {"state": "changed" if any(f["change"] != "unchanged" for f in files) else "unchanged",
                "basis": "path and Git blob identity only; file contents were not interpreted",
                "files": files}

    @staticmethod
    def _diff_items(v1_packages, v1_files, v1_unsupported, v2_packages, v2_files,
                    v2_unsupported, review_by_id):
        output = []
        for package_id in sorted(set(v1_packages) | set(v2_packages)):
            old_package, new_package = v1_packages.get(package_id), v2_packages.get(package_id)
            same = (old_package is not None and new_package is not None
                    and old_package == new_package)
            change = ("added" if old_package is None else "deleted" if new_package is None
                      else "unchanged" if same else "modified")
            previous = review_by_id.get(package_id)
            old_files, new_files = v1_files.get(package_id, {}), v2_files.get(package_id, {})
            old_unsupported = v1_unsupported.get(package_id, [])
            new_unsupported = v2_unsupported.get(package_id, [])
            old_incomplete = old_package is not None and (
                old_package["mode"] != "40000" or bool(old_unsupported))
            new_incomplete = new_package is not None and (
                new_package["mode"] != "40000" or bool(new_unsupported))
            old_status = "not_present" if old_package is None else "restricted" if old_incomplete else "ready"
            new_status = "not_present" if new_package is None else "restricted" if new_incomplete else "ready"
            output.append({
                "id": package_id, "change": change,
                "v1_tree_oid": old_package["oid"] if old_package and old_package["mode"] == "40000" else None,
                "v2_tree_oid": new_package["oid"] if new_package and new_package["mode"] == "40000" else None,
                "v1_entry_mode": old_package["mode"] if old_package else None,
                "v2_entry_mode": new_package["mode"] if new_package else None,
                "v1_source_status": old_status, "v2_source_status": new_status,
                "unsupported_entries": {"v1": old_unsupported, "v2": new_unsupported},
                "dependency_evidence": ReviewChoiceSourceUpdates._metadata_evidence(
                    old_files, new_files, _is_dependency_file,
                    incomplete=old_incomplete or new_incomplete),
                "license_evidence": ReviewChoiceSourceUpdates._metadata_evidence(
                    old_files, new_files, _is_license_file,
                    incomplete=old_incomplete or new_incomplete),
                "previous_review": previous,
                "v2_review_status": "unknown_requires_new_review" if new_package is not None else "unknown_not_present",
                "old_review_inherited": False,
                "approved": False, "enabled": False,
            })
        return output

    def _load_v1(self, job_id):
        _, manifest, selection = self.library._load(job_id)
        if not is_review_choice(manifest):
            raise ValueError("current source update requires a ReviewChoice job")
        if not selection["accepted"]:
            raise ValueError("source update requires an accepted V1 choice")
        source = manifest["source"]
        if self._identity_map(source) == "remote":
            source_identity(source)
        if not selection["selected_ids"]:
            raise ValueError("source update requires at least one selected V1 package")
        review_by_id = {
            item["asset_id"]: {"version": item["review_version"],
                               "conclusion": item["primary_conclusion"]}
            for item in manifest["catalog"]["items"]
        }
        return manifest, selection, source, review_by_id

    def prepare(self, job_id, v2_commit, *, local_repository=None, fetch_remote=False):
        with ReviewedLibrary(self.library.root)._locked("source-update.lock"):
            return self._prepare(job_id, v2_commit, local_repository=local_repository,
                                 fetch_remote=fetch_remote)

    def _prepare(self, job_id, v2_commit, *, local_repository=None, fetch_remote=False):
        if type(fetch_remote) is not bool:
            raise ValueError("explicit fetch_remote boolean required")
        if not isinstance(v2_commit, str) or re.fullmatch(r"[0-9a-f]{40}", v2_commit) is None:
            raise ValueError("full explicit V2 commit required")
        _, _, v1_source, review_by_id = self._load_v1(job_id)
        if v2_commit == v1_source["commit"]:
            raise ValueError("V2 commit must differ from V1")
        v2_source = {"repository": v1_source["repository"], "commit": v2_commit}
        update_id = digest({"schema": SCHEMA, "job_id": job_id, "v1": v1_source, "v2": v2_source})
        update_root = self._update_root(update_id)
        update_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        record_path = self._record_path(update_id)
        if record_path.exists():
            record = self._read_record(update_id)
            if record.get("job_id") != job_id or record.get("source") != {
                    "repository": v1_source["repository"], "v1_commit": v1_source["commit"],
                    "v2_commit": v2_commit}:
                raise ValueError("source update identity changed")
            if record.get("state") == "prepared":
                return self.status(update_id)
            if record.get("state") == "needs_explicit_fetch" and not fetch_remote:
                return self._summary(record)
        may_fetch_remote = fetch_remote and self._identity_map(v2_source) == "remote"
        network_attempted = None if may_fetch_remote else False
        record = {
            "schema": SCHEMA, "update_id": update_id, "job_id": job_id,
            "state": "preparing", "source": {"repository": v1_source["repository"],
                                                   "v1_commit": v1_source["commit"],
                                                   "v2_commit": v2_commit},
            "v1": {"commit": v1_source["commit"]}, "v2": {"commit": v2_commit},
            "counts": {"added": 0, "modified": 0, "deleted": 0, "unchanged": 0},
            "candidate_root": update_root.relative_to(self.library.root).as_posix(),
            "approved": False, "enabled": False, "old_review_inherited": False,
            "network_attempted": network_attempted,
            "attempts": self._read_record(update_id).get("attempts", []) if record_path.exists() else [],
        }
        record["attempts"].append({"fetch_requested": fetch_remote, "state": "preparing",
                                   "network_attempted": network_attempted})
        attempt = record["attempts"][-1]
        _json(record_path, record)
        try:
            v1_snapshot, v1_identity, _, _ = self._load_snapshot(
                v1_source, job_id, "v1", update_root)
            record["v1"] = v1_identity
            _json(record_path, record)
            v2_snapshot, v2_identity, _, v2_receipt = self._load_snapshot(
                v2_source, job_id, "v2", update_root,
                local_repository=local_repository, fetch_remote=fetch_remote)
            if v2_receipt is None:
                network_attempted = False
            elif type(v2_receipt.get("network_attempted")) is bool:
                network_attempted = v2_receipt["network_attempted"]
            else:
                network_attempted = None
            record["v2"] = v2_identity
            record["network_attempted"] = network_attempted
            attempt["network_attempted"] = network_attempted
            _json(record_path, record)
            if v1_snapshot.commit != v1_source["commit"] or v2_snapshot.commit != v2_commit:
                raise ValueError("source commit identity mismatch")
            v1_root, v1_packages, v1_files, v1_unsupported = self._tree_inventory(v1_snapshot)
            v2_root, v2_packages, v2_files, v2_unsupported = self._tree_inventory(v2_snapshot)
            if v1_root != v1_identity["root_tree"] or v2_root != v2_identity["root_tree"]:
                raise ValueError("source tree identity mismatch")
            self._recheck_snapshot(v1_source, job_id, "v1", update_root, v1_identity)
            self._recheck_snapshot(v2_source, job_id, "v2", update_root, v2_identity)
            items = self._diff_items(v1_packages, v1_files, v1_unsupported,
                                     v2_packages, v2_files, v2_unsupported, review_by_id)
            counts = {kind: sum(item["change"] == kind for item in items)
                      for kind in ("added", "modified", "deleted", "unchanged")}
            v1_identity = {**v1_identity, "root_tree": v1_root}
            v2_identity = {**v2_identity, "root_tree": v2_root}
            diff = {"schema": SCHEMA, "update_id": update_id, "items": items}
            _json(safe_path(update_root, update_root / "diff.json"), diff)
            record.update(state="prepared", v1=v1_identity, v2=v2_identity, counts=counts,
                          diff_digest=digest(diff), network_attempted=network_attempted)
            attempt.update(state="prepared", network_attempted=network_attempted)
            record.pop("last_failure", None)
        except (RemoteFetchError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            if isinstance(error, RemoteFetchError):
                state = "needs_explicit_fetch" if error.status == "needs_explicit_fetch" else "failed"
                if error.status == "needs_explicit_fetch":
                    network_attempted = False
                failure = {"code": error.status, "detail": str(error),
                           "network_attempted": network_attempted, "automatic_retry": False}
            else:
                state = "failed"
                if isinstance(error, subprocess.TimeoutExpired):
                    code = "source_update_timeout"
                elif isinstance(error, subprocess.SubprocessError):
                    code = "source_update_subprocess_error"
                else:
                    code = ("source_changed_during_update" if str(error) ==
                            "source changed during update preparation" else "source_update_failed")
                failure = {"code": code, "detail": str(error),
                           "network_attempted": network_attempted, "automatic_retry": False}
            record.update(state=state, last_failure=failure, network_attempted=network_attempted)
            attempt.update(state=state, failure=failure, network_attempted=network_attempted)
            _json(record_path, record)
            return self._summary(record)
        _json(record_path, record)
        return self._summary(record)

    def status(self, update_id):
        record = self._read_record(update_id)
        if record.get("state") == "prepared":
            diff_path = safe_path(self._update_root(update_id), self._update_root(update_id) / "diff.json")
            if not diff_path.is_file():
                raise ValueError("prepared source update diff missing")
            diff = self.library._read_json(diff_path)
            if digest(diff) != record.get("diff_digest") or diff.get("update_id") != update_id:
                raise ValueError("prepared source update diff identity mismatch")
        return self._summary(record)

    def items(self, update_id, *, offset=0, limit=50):
        if type(offset) is not int or offset < 0:
            raise ValueError("nonnegative item offset required")
        if type(limit) is not int or not 1 <= limit <= MAX_PAGE_SIZE:
            raise ValueError("items limit must be 1..100")
        summary = self.status(update_id)
        if summary["state"] != "prepared":
            return {"update_id": update_id, "offset": offset, "limit": limit,
                    "total": 0, "items": [], "state": summary["state"]}
        path = safe_path(self._update_root(update_id), self._update_root(update_id) / "diff.json")
        diff = self.library._read_json(path)
        items = diff["items"]
        return {"update_id": update_id, "offset": offset, "limit": limit,
                "total": len(items), "items": items[offset:offset + limit], "state": "prepared"}

    def candidate(self, update_id, item_id, *, require_v1_choice=False):
        """Reopen one prepared package from its fixed V2 snapshot without fetching."""
        if not isinstance(item_id, str) or item_id.count("/") != 1:
            raise ValueError("typed capability ID required")
        plural, identifier = item_id.split("/", 1)
        if plural not in {"skills", "experts"}:
            raise ValueError("typed capability ID required")
        _component(identifier)
        summary = self.status(update_id)
        record = self._read_record(update_id)
        if summary["state"] != "prepared":
            raise ValueError("source update is not fully prepared")
        _, manifest, selection = self.library._load(record["job_id"])
        if not is_review_choice(manifest):
            raise ValueError("source update base must be a ReviewChoice release")
        source = record.get("source")
        if (not isinstance(source, dict)
                or source != {"repository": manifest["source"]["repository"],
                              "v1_commit": manifest["source"]["commit"],
                              "v2_commit": record.get("v2", {}).get("commit")}):
            raise ValueError("source update base or candidate source changed")
        expected_update_id = digest({"schema": SCHEMA, "job_id": record["job_id"],
                                     "v1": {"repository": source["repository"],
                                            "commit": source["v1_commit"]},
                                     "v2": {"repository": source["repository"],
                                            "commit": source["v2_commit"]}})
        if expected_update_id != update_id:
            raise ValueError("source update ID does not bind its fixed V1 and V2 sources")
        if require_v1_choice:
            if not selection["accepted"] or item_id not in selection["selected_ids"]:
                raise ValueError("V1 choice withdrawn or item not selected")
            self.library._verify_complete(item_id, record["job_id"], manifest, selection)
        else:
            if not selection["accepted"] or item_id not in selection["selected_ids"]:
                raise ValueError("V1 choice withdrawn or item not selected")
            trust = self.library._read_json(self.library._job(record["job_id"]) / "trust.json")
            if not any(event["kind"] == "choose" and event["selection"]["accepted"]
                       and item_id in event["selection"]["selected_ids"]
                       for event in trust["events"]):
                raise ValueError("source update has no prior V1 selection for this capability")

        if record.get("v2", {}).get("commit") != source["v2_commit"]:
            raise ValueError("candidate commit binding changed")
        diff = self.library._read_json(safe_path(self._update_root(update_id),
                                                  self._update_root(update_id) / "diff.json"))
        item = next((value for value in diff["items"] if value["id"] == item_id), None)
        if (item is None or item["change"] == "deleted" or item["v2_source_status"] != "ready"
                or not isinstance(item["v2_tree_oid"], str)):
            raise ValueError("V2 package is missing, incomplete, or unsupported")

        update_root = self._update_root(update_id)
        if source["repository"].startswith("file:"):
            snapshot = LocalGitSnapshot(self.library._safe(update_root / "snapshot-v2.git"),
                                        source["v2_commit"])
            identity = self._local_identity(snapshot)
        else:
            manager = SharedRemoteSnapshot(self.library._safe(update_root / "v2-sources"),
                                           {"repository": source["repository"],
                                            "commit": source["v2_commit"]},
                                           transport=self.library.source_transport)
            snapshot, receipt = manager.acquire(allow_fetch=False)
            identity = {"commit": snapshot.commit, "root_tree": receipt["root_tree"],
                        "tree_entries": receipt["tree_entries"]}
        self._recheck_snapshot({"repository": source["repository"], "commit": source["v2_commit"]},
                               record["job_id"], "v2", update_root, record["v2"])
        if (snapshot.commit != source["v2_commit"]
                or identity.get("root_tree") != record["v2"].get("root_tree")):
            raise ValueError("V2 source snapshot identity changed")
        result = {"id": item_id, "type": "skill" if plural == "skills" else "expert",
                  "source": {"commit": source["v2_commit"], "tree_oid": item["v2_tree_oid"]},
                  "scope": "complete_package"}
        plan = preview_package(snapshot, item_id, **self.library.package_limits)
        self.library._bound_source(result, plan)
        return {"update_id": update_id, "job_id": record["job_id"], "item": item,
                "result": result, "snapshot": snapshot, "plan": plan,
                "source": {"repository": source["repository"], "commit": source["v2_commit"],
                           "tree_oid": item["v2_tree_oid"]}}
