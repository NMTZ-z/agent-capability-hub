"""Host-confirmed local release trials. Separate retained bytes and scoped reads."""
from __future__ import annotations

import copy
from contextvars import ContextVar
from dataclasses import dataclass, replace
import fcntl
import json
from pathlib import Path
import os
import re
import stat
import tempfile

from .local_git_source import LocalGitSnapshot, inspect_files, read_regular, safe_path, write_once
from .maintainer_results import digest, evaluate_selection, select_release, validate_release
from .maintainer_declarations import is_declaration, entry_path, acquired_tree_oid
from .package_intake import PackageInbox
from .reviewed_library import AdmissionBusy, ReviewedLibrary, _component, _json
from .registry.models import VerifiedMaintainerCapability
from .aliases import load_aliases
from .semantic import SearchCandidate, rank_search
from .remote_git_source import (SharedRemoteSnapshot, RemoteFetchError, acquisition_plan,
                                FETCH_TIMEOUT_SECONDS, FETCH_LOW_SPEED_SECONDS, FETCH_LOW_SPEED_BYTES_PER_SECOND)

_UNSET = object()
_BACKGROUND_WRITER_ATTEMPT = ContextVar("ach_background_writer_attempt", default=None)


def library_contract(*, consent_available=False):
    return {
        "declaration_mode": "ach.maintainer-declaration/1; primary guidance only; no historical evidence reconstruction",
        "contract_id": "ach.maintainer-library", "contract_version": "0.3.1", "stage": "C3_fixed_remote_adapter",
        "trusted_host_adapter_configured": consent_available, "default_cli_adapter_available": True,
        "session_confirmation_adapter": "MCP form elicitation, availability checked per connection",
        "scope": "core regression uses original fixtures and injected transport; real acquisition requires a version-bound instance receipt; no full asset acceptance implied",
        "steps": ["list_maintainer_releases", "get_maintainer_release_items", "get_maintainer_host_confirmation",
                  "preview_maintainer_release", "confirm_maintainer_release", "resume_maintainer_release", "get_maintainer_library_status",
                  "search_capabilities", "inspect_skill or get_expert_playbook", "preview operation=withdraw then confirm"],
        "choice": "normal serve uses session elicitation after server-bound preview; host must present the explicit choice under its policy; package/caller accepted fields cannot authorize",
        "authentication": "host adapter is a trust boundary, not built-in authenticated human identity; tests use synthetic decisions",
        "source": "selected canonical local repository or https://github.com/OWNER/REPO plus exact commit; remote identity stays separate from shared private cache; fetch_remote=true required for cache miss; no checkout/hooks/scripts/submodules/LFS",
        "remote_acquisition": {"transport": "GitHub HTTPS shallow Git using existing Git", "shared_by": ["repository", "commit"],
            "core_regression_network_tested": False, "whole_snapshot_may_include_unselected_or_hold_objects": True,
            "exposure": "object cache only; only selected bound projections may become readable",
            "refusal": "401/403/429 or redirects stop this source/commit for operator review; no automatic retry or alternate account/protocol/mirror"},
        "verification": "no caller observations accepted; actual no-follow regular file reads independently compute full/readable inventories, SHA256 and Git mode",
        "recovery": "per-item atomic entries, resume identical files and verify committed entries; derive counts from bytes; never overwrite differing packages",
        "reads": "recheck active trust and complete/readable bindings on every read; UTF-8 whole files only; retained opaque attachments are not returned",
        "withdrawal": "blocks subsequent supported reads and discovery, including after restart; preserves data and choice history; cannot erase already delivered text",
        "dependencies": "readiness unverified; no installation, execution or action permission granted",
        "search": "live verified cards and resolver snapshots; status/readiness filters reflect known state, unknown domains stay unknown; native install returns explicit MCP-available/not-supported status",
        "limits": {"transfer_timeout_seconds": FETCH_TIMEOUT_SECONDS, "transfer_low_speed_seconds": FETCH_LOW_SPEED_SECONDS,
                   "transfer_low_speed_bytes_per_second": FETCH_LOW_SPEED_BYTES_PER_SECOND, "files_per_package": 1000,
                   "bytes_per_package": 8000000, "git_snapshot_bytes": 1000000000, "total_source_cache_bytes": 2000000000,
                   "git_object_bytes": 128000000, "git_expanded_bytes": 2000000000,
                   "git_object_files": 100000, "source_budget_max_free_fraction": 0.05, "recommended_ten_is_total_capacity": False},
        "not_implemented": ["real_source_acceptance", "historical_evidence_migration", "other_remote_providers", "credentialed_remote_sources",
                            "partial_byte_scopes", "binary_readable_projections", "actual_host_policy_acceptance", "native_release_installation"],
        "onboarding_guide": "正常 serve 使用 --maintainer-release 指定已核验本地发行说明。发现、分页预览与宿主确认后，resume_maintainer_release 获取已选来源。本地源仍传 local_repository；GitHub固定远端源保留原repository/commit身份，首次显式传 fetch_remote=true，后续不传即可离线复用共享快照。不得把远端URI改为缓存file URI。整仓快照可能含未选/hold对象，仅留私有对象缓存；读取仍逐项校验受认可范围。401/403/429或重定向停止，不换路线或自动重试。status对账后search/resolve_task再按类型读取；撤回仍停止读取并保留数据。10项不是容量。核心回归使用注入传输；真实获取结果以本实例收据为准，不等于全库准入。capacity_exceeded表示项目容量上限，disk_insufficient表示可用空间或文件系统配额不足，network_unavailable表示已识别的网络/超时错误；未知Git失败为transport_failed。均不自动重试。",
    }


@dataclass(frozen=True)
class HostDecision:
    """Trusted host adapter's response to a real consent event; not package data.

    No cryptographic human authentication is claimed. The local operator controls
    this callback and the data root. Synthetic tests inject synthetic decisions.
    """
    accepted: bool
    event_id: str
    source: str = "operator_callback"


class MaintainerLibrary:
    def __init__(self, root, *, consent_handler=None, source_transport=None):
        self.inbox = PackageInbox(Path(root))
        self.root = self.inbox.root
        self.base = self.root / ".maintainer-library"
        self.consent_handler = consent_handler
        self.source_transport = source_transport  # Trusted injection seam, never a caller/package transport.

    def _safe(self, path):
        return self.inbox._safe(path)

    def _locked(self, *, shared=False):
        # Share the admission lock with the independent-review path.
        return ReviewedLibrary(self.root)._locked(shared=shared)

    def _read_json(self, path):
        path = self._safe(path)
        raw, _ = read_regular(self.root, path.relative_to(self.root).as_posix())
        return json.loads(raw)

    def _job(self, job_id):
        if not isinstance(job_id, str) or not re.fullmatch("[0-9a-f]{64}", job_id):
            raise ValueError("invalid release job ID")
        return self._safe(self.base / "runs" / job_id)

    def _entry(self, item_id):
        parts = item_id.split("/")
        if len(parts) != 2 or parts[0] not in {"skills", "experts"}:
            raise ValueError("typed capability ID required")
        _component(parts[1])
        return self._safe(self.base / "entries" / parts[0] / parts[1])

    def _decision(self, request):
        if self.consent_handler is None:
            raise ValueError("trusted host consent adapter required; package/caller accepted fields are not authorization")
        decision = self.consent_handler(copy.deepcopy(request))
        if (not isinstance(decision, HostDecision) or type(decision.accepted) is not bool
                or not isinstance(decision.event_id, str) or not decision.event_id.strip()
                or len(decision.event_id) > 200):
            raise ValueError("invalid trusted host decision")
        return decision

    def _save_choice(self, job, manifest, selection, decision, kind):
        previous = self._read_json(job / "trust.json") if (job / "trust.json").exists() else {"events": []}
        # Validate existing chain before appending; no implicit repair of authority.
        if previous["events"]:
            self._selection(manifest, previous)
        events = previous["events"]
        body = {"sequence": len(events), "host_event_id": decision.event_id, "kind": kind,
                "selection": selection, "previous": events[-1]["digest"] if events else None,
                "confirmation_source": decision.source}
        events.append({**body, "digest": digest(body)})
        _json(self._safe(job / "trust.json"), {"events": events})

    def choose(self, manifest, *, expected_digest, selected_ids, expected_trust_revision=_UNSET):
        """Request consent from the configured host, never from a source package."""
        manifest = copy.deepcopy(manifest)
        from .review_catalog import is_review_choice
        if is_review_choice(manifest) and type(self) is MaintainerLibrary:
            raise ValueError("review-choice manifests require their isolated ReviewChoiceLibrary")
        validate_release(manifest)
        preview = select_release(manifest, expected_digest=expected_digest, selected_ids=selected_ids, accepted=False)
        for item_id in preview["selected_ids"]:
            self._entry(item_id)
        decision = self._decision({"operation": "choose_maintainer_release", "release_id": manifest["release_id"],
            "manifest_digest": expected_digest, "publisher": manifest["publisher"], "statement": manifest["statement"],
            "method": manifest["method"], "standard": manifest["standard"], "source": manifest["source"],
            "selected_ids": preview["selected_ids"], "exceptions": manifest["exceptions"],
            "manifest": manifest,
            "meaning": "trust this fixed result for guidance; no dependency installation or action permissions"})
        selection = select_release(manifest, expected_digest=expected_digest, selected_ids=selected_ids, accepted=decision.accepted)
        with self._locked():
            job = self._job(expected_digest)
            self._check_revision(expected_digest, expected_trust_revision)
            if (job / "manifest.json").exists():
                if self._read_json(job / "manifest.json") != manifest:
                    raise ValueError("stored manifest changed; overwrite refused")
            else:
                _json(self._safe(job / "manifest.json"), manifest)
            self._save_choice(job, manifest, selection, decision, "choose")
        return {"job_id": expected_digest, "accepted": decision.accepted, "host_event_id": decision.event_id,
                "human_authentication_claimed": False, "execution_authorized": False, "status": self.status(expected_digest)}

    def _selection(self, manifest, trust):
        if not isinstance(trust, dict) or set(trust) != {"events"} or not trust["events"]:
            raise ValueError("trusted selection missing")
        previous = None
        for i, event in enumerate(trust["events"]):
            if set(event) - {"confirmation_source"} != {"sequence", "host_event_id", "kind", "selection", "previous", "digest"}:
                raise ValueError("invalid choice event")
            body = {k: v for k, v in event.items() if k != "digest"}
            if event["sequence"] != i or event["previous"] != previous or digest(body) != event["digest"]:
                raise ValueError("choice history changed")
            selected = event["selection"]
            check = select_release(manifest, expected_digest=digest(manifest),
                                   selected_ids=selected.get("selected_ids"), accepted=selected.get("accepted"))
            if (check != selected or event["kind"] not in {"choose", "withdraw"}
                    or (event["kind"] == "withdraw" and selected["accepted"])):
                raise ValueError("choice binding changed")
            previous = event["digest"]
        return trust["events"][-1]["selection"]

    def _load(self, job_id):
        job = self._job(job_id)
        manifest = self._read_json(job / "manifest.json")
        if digest(manifest) != job_id:
            raise ValueError("release manifest changed")
        validate_release(manifest)
        selection = self._selection(manifest, self._read_json(job / "trust.json"))
        return job, manifest, selection

    def trust_revision(self, job_id):
        path = self._safe(self._job(job_id) / "trust.json")
        return digest(self._read_json(path)) if path.exists() else None

    def _check_revision(self, job_id, expected):
        if expected is not _UNSET and self.trust_revision(job_id) != expected:
            raise ValueError("trust changed since preview; no stale confirmation applied")

    def withdraw(self, job_id, *, expected_trust_revision=_UNSET):
        _, manifest, selection = self._load(job_id)
        decision = self._decision({"operation": "withdraw_maintainer_release", "release_id": manifest["release_id"],
                                   "manifest_digest": job_id, "selected_ids": selection["selected_ids"],
                                   "meaning": "stop supported reads; retain packages and all choice receipts"})
        if not decision.accepted:
            return {"withdrawn": False, "job_id": job_id}
        with self._locked():
            self._check_revision(job_id, expected_trust_revision)
            job, manifest, selection = self._load(job_id)
            declined = select_release(manifest, expected_digest=job_id, selected_ids=selection["selected_ids"], accepted=False)
            self._save_choice(job, manifest, declined, decision, "withdraw")
        return {"withdrawn": True, "job_id": job_id, "data_deleted": False, "status": self.status(job_id)}

    def _observed(self, result, complete, readable):
        full_files, full_bytes = inspect_files(self._safe(complete))
        read_files, read_bytes = inspect_files(self._safe(readable))
        return {"source": result["source"], "complete_files": full_files, "readable_files": read_files}, full_bytes, read_bytes

    def _verify_entry(self, item_id, job_id, manifest, selection):
        if is_declaration(manifest):
            return self._verify_declaration(item_id, job_id, manifest)
        target = self._entry(item_id)
        metadata = self._read_json(target / "entry.json")
        result = next(r for r in manifest["results"] if r["id"] == item_id)
        if metadata != {"job_id": job_id, "item_id": item_id, "result_digest": digest(result),
                        "source_verified_at_acquisition": result["source"]}:
            raise ValueError("existing package belongs to another result; overwrite refused")
        observed, _, readable = self._observed(result, target / "complete", target / "readable")
        state = next(r for r in evaluate_selection(manifest, selection, {item_id: observed})["items"] if r["id"] == item_id)
        if state["state"] != "eligible_for_future_admission":
            raise ValueError("package is not readable: " + state["state"])
        decoded = {}
        for path, raw in readable.items():
            text = raw.decode("utf-8")
            if "\0" in text:
                raise ValueError("opaque readable content is not supported in C")
            decoded[path] = text
        return result, decoded

    def _verify_declaration(self, item_id, job_id, manifest):
        result = next(r for r in manifest["results"] if r["id"] == item_id)
        target = self._entry(item_id)
        receipt = self._read_json(target / "entry.json")
        if (set(receipt) != {"job_id", "item_id", "result_digest", "source_verified_at_acquisition", "acquisition_inventory", "readable_inventory", "entry_path", "trust_basis"}
                or receipt["job_id"] != job_id or receipt["item_id"] != item_id
                or receipt["result_digest"] != digest(result)
                or receipt["source_verified_at_acquisition"] != result["source"]
                or receipt["trust_basis"] != "maintainer_declaration_not_historical_evidence"):
            raise ValueError("declaration acquisition receipt mismatch")
        full, contents = inspect_files(self._safe(target / "complete"))
        readable, text_bytes = inspect_files(self._safe(target / "readable"))
        # The receipt describes acquired bytes, not historical review evidence.
        if full != receipt["acquisition_inventory"] or readable != receipt["readable_inventory"]:
            raise ValueError("declaration acquired bytes changed")
        if acquired_tree_oid(full, contents) != result["source"]["tree_oid"]:
            raise ValueError("acquired bytes no longer match fixed Git source tree")
        selected = entry_path(result, contents)
        if (selected != receipt["entry_path"] or set(text_bytes) != {selected}
                or text_bytes[selected] != contents[selected]):
            raise ValueError("declaration primary guidance scope changed")
        return result, {selected: text_bytes[selected].decode("utf-8")}

    def _admit_declaration(self, job_id, job, manifest, result, snapshot):
        item_id = result["id"]
        package = snapshot.package(item_id)
        if package["source"] != result["source"]:
            raise ValueError("fixed Git source tree differs from declaration")
        full, contents = package["complete_files"], package["contents"]
        selected = entry_path(result, contents)
        readable = [f for f in full if f["path"] == selected]
        if len(readable) != 1:
            raise ValueError("primary guidance inventory missing")
        target = self._entry(item_id)
        if self._safe(self.root / "library" / item_id).exists():
            raise ValueError("existing independent-review/legacy package; overwrite refused")
        if target.exists():
            self._verify_declaration(item_id, job_id, manifest)
            return
        staging = self._safe(self.base / "staging"); staging.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="declaration-", dir=staging) as temporary:
            entry = Path(temporary) / "entry"; entry.mkdir()
            for name, files in (("complete", full), ("readable", readable)):
                directory = entry / name; directory.mkdir()
                for file in files:
                    write_once(directory, file["path"], contents[file["path"]], file["mode"])
                observed, _ = inspect_files(directory)
                if observed != files:
                    raise ValueError("staged declaration bytes differ from Git snapshot")
            _json(entry / "entry.json", {"job_id": job_id, "item_id": item_id,
                "result_digest": digest(result), "source_verified_at_acquisition": result["source"],
                "acquisition_inventory": full, "readable_inventory": readable, "entry_path": selected,
                "trust_basis": "maintainer_declaration_not_historical_evidence"})
            self._safe(target.parent).mkdir(parents=True, exist_ok=True)
            self._safe(target)
            if target.exists():
                raise ValueError("concurrent entry exists; overwrite refused")
            os.rename(entry, target)

    def _progress(self, job, item_id, state, reason=None, **details):
        path = self._safe(job / "progress.json")
        value = self._read_json(path) if path.exists() else {}
        value[item_id] = {"state": state, **({"reason": reason} if reason else {}), **details}
        _json(path, value)

    def _acquisition_progress(self, job, **details):
        details.setdefault("writer_attempt", _BACKGROUND_WRITER_ATTEMPT.get())
        path = self._safe(job / "progress.json")
        value = self._read_json(path) if path.exists() else {}
        current = value.get("_acquisition", {})
        value["_acquisition"] = {**current, **details}
        _json(path, value)

    def _writer_active(self):
        return self._lock_active(self.inbox.base / "admission.lock")

    def _lock_active(self, path):
        lock = self._safe(path)
        try:
            descriptor = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return False
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return None
            try:
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            return False
        except OSError:
            return None
        finally:
            os.close(descriptor)

    def status(self, job_id):
        return self._status_with_verification(job_id, self._verified_status_fields)

    def _verified_status_fields(self, item_id, job_id, manifest, selection):
        self._verify_entry(item_id, job_id, manifest, selection)
        return {"state": "admitted", "content_enabled": True, "filesystem_verified": True}

    def _status_with_verification(self, job_id, verified_fields):
        job, manifest, selection = self._load(job_id)
        prior = self._read_json(job / "progress.json") if (job / "progress.json").exists() else {}
        exceptions = {r["id"]: r for r in manifest["exceptions"]}
        items = []
        for item_id in selection["selected_ids"]:
            item = {"id": item_id, "type": "skill" if item_id.startswith("skills/") else "expert",
                    "content_enabled": False, "dependency_readiness": "unverified", "execution_authorized": False}
            if not selection["accepted"]:
                item["state"] = "trust_not_active"
            elif item_id in exceptions:
                item.update(state=exceptions[item_id]["state"], reason=exceptions[item_id]["reason"])
            else:
                try:
                    if self._entry(item_id).exists():
                        item.update(verified_fields(item_id, job_id, manifest, selection))
                    else:
                        saved = prior.get(item_id, {})
                        state = saved.get("state", "needs_content")
                        if state in {"admitted", "verified"}:
                            state = "needs_content"
                        item.update(state=state)
                        if "reason" in saved:
                            item["reason"] = saved["reason"]
                except (OSError, ValueError, KeyError, StopIteration) as error:
                    item.update(state="binding_mismatch", reason=str(error))
            items.append(item)
        return {"job_id": job_id, "release_id": manifest["release_id"], "selected_total": len(items),
                "items": items, "admitted": sum(x["content_enabled"] for x in items),
                "exceptions_or_pending": sum(not x["content_enabled"] for x in items),
                "source_commit": manifest["source"]["commit"], "source_repository": manifest["source"]["repository"],
                "last_acquisition": self._read_json(job / "acquisition.json") if (job / "acquisition.json").exists() else None,
                "source_acquisition_plan": acquisition_plan(manifest["source"]), "execution_authorized": False}

    def _status_while_locked(self, job_id):
        """Subclass hook for resume's early returns while the admission lock is held."""
        return self.status(job_id)

    def _download(self, job, result, snapshot):
        package = snapshot.package(result["id"])
        if package["source"] != result["source"] or package["complete_files"] != result["binding"]["complete_files"]:
            raise ValueError("fixed Git package differs from maintainer binding")
        download = self._safe(job / "downloads" / digest(result["id"]))
        complete = self._safe(download / "complete")
        complete.mkdir(parents=True, exist_ok=True)
        for file in package["complete_files"]:
            write_once(complete, file["path"], package["contents"][file["path"]], file["mode"])
        actual, contents = inspect_files(complete)
        if actual != package["complete_files"]:
            raise ValueError("download contains extra or changed files")
        _json(self._safe(download / "source.json"), package["source"])
        return contents

    def _admit(self, job_id, job, manifest, selection, result, full_bytes, projection_directory):
        item_id, binding = result["id"], result["binding"]
        target = self._entry(item_id)
        if self._safe(self.root / "library" / item_id).exists():
            raise ValueError("existing independent-review/legacy package; overwrite refused")
        if target.exists():
            self._verify_entry(item_id, job_id, manifest, selection)
            return
        if binding["readable_kind"] == "unchanged_files":
            readable = {f["path"]: full_bytes[binding["mapping"][f["path"]]] for f in binding["readable_files"]}
        else:
            if projection_directory is None:
                raise ValueError("existing sanitized artifact directory required; no rewriting")
            source = Path(projection_directory)
            if not source.is_absolute() or source.resolve() != source:
                raise ValueError("canonical artifact directory required")
            files, readable = inspect_files(safe_path(source, source / item_id))
            if files != binding["readable_files"]:
                raise ValueError("sanitized artifact differs from release binding")
        # A/B partial-byte scopes are already rejected. C only exposes UTF-8 whole files.
        for raw in readable.values():
            if "\0" in raw.decode("utf-8"):
                raise ValueError("opaque readable content unsupported")
        staging = self._safe(self.base / "staging"); staging.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="entry-", dir=staging) as temporary:
            entry = Path(temporary) / "entry"; entry.mkdir()
            for name, data in (("complete", full_bytes), ("readable", readable)):
                (entry / name).mkdir()
                for file in binding["complete_files" if name == "complete" else "readable_files"]:
                    write_once(entry / name, file["path"], data[file["path"]], file["mode"])
            observed, _, _ = self._observed(result, entry / "complete", entry / "readable")
            verdict = next(x for x in evaluate_selection(manifest, selection, {item_id: observed})["items"] if x["id"] == item_id)
            if verdict["state"] != "eligible_for_future_admission":
                raise ValueError("staged bytes do not match release")
            _json(entry / "entry.json", {"job_id": job_id, "item_id": item_id, "result_digest": digest(result),
                                         "source_verified_at_acquisition": result["source"]})
            self._safe(target.parent).mkdir(parents=True, exist_ok=True)
            self._safe(target)
            if target.exists():
                raise ValueError("concurrent entry exists; overwrite refused")
            os.rename(entry, target)

    def resume(self, job_id, *, local_repository=None, projection_directory=None, max_items=None, fetch_remote=False):
        from .review_catalog import is_review_choice
        if max_items is not None and (type(max_items) is not int or max_items < 1):
            raise ValueError("positive item limit required")
        if type(fetch_remote) is not bool:
            raise ValueError("explicit fetch_remote boolean required")
        with self._locked():
            job, manifest, selection = self._load(job_id)
            if not selection["accepted"]:
                return self._status_while_locked(job_id)
            progress_path = self._safe(job / "progress.json")
            progress_records = self._read_json(progress_path) if progress_path.exists() else {}
            self._acquisition_progress(job, phase="preparing_source", current_item=None,
                                       packages_total=len(selection["selected_ids"]), last_item=None,
                                       current_package_bytes_verified=None, current_package_bytes_total=None,
                                       current_package_files_verified=None, current_package_files_total=None)
            acquisition = None
            source_identity = manifest["source"]
            if source_identity["repository"].startswith("file:"):
                if fetch_remote:
                    raise ValueError("local source cannot use remote transport")
                snapshot = LocalGitSnapshot(self._safe(job / "source.git"), source_identity["commit"])
                if local_repository is not None:
                    self._acquisition_progress(job, phase="reading_local_snapshot", current_item=None)
                    source = Path(local_repository)
                    if not source.is_absolute() or source.resolve() != source or source.as_uri() != source_identity["repository"]:
                        raise ValueError("source must be the selected canonical local repository; no URLs or alternate transport")
                    if source == self.root or source in self.root.parents or self.root in source.parents:
                        raise ValueError("source and data root must be separate")
                    acquisition = snapshot.acquire(source)
            else:
                if local_repository is not None:
                    raise ValueError("remote identity cannot be replaced by a local repository or cache URI")
                wanted = [r for r in manifest["results"] if r["id"] in selection["selected_ids"]]
                if not wanted:
                    return {**self._status_while_locked(job_id), "acquisition": {"status": "no_selected_results", "network_attempted": False}, "processed_this_run": 0}
                manager = SharedRemoteSnapshot(self._safe(self.base / "sources"), source_identity, transport=self.source_transport)
                self._acquisition_progress(job, phase=("fetching_snapshot" if fetch_remote and not manager.cache.exists()
                                                        else "verifying_snapshot" if manager.cache.exists()
                                                        else "awaiting_explicit_fetch"),
                                           current_item=None)
                try:
                    snapshot, acquisition = manager.acquire(allow_fetch=fetch_remote)
                except RemoteFetchError as error:
                    acquisition = {**error.receipt(), "source": source_identity, "cache_key": manager.key}
                    _json(self._safe(job / "acquisition.json"), acquisition)
                    for result in wanted:
                        if not self._entry(result["id"]).exists():
                            self._progress(job, result["id"], "pending_source", str(error))
                    self._acquisition_progress(job, phase="waiting_for_retry", current_item=None,
                                               source_status=error.status)
                    return {**self._status_while_locked(job_id), "acquisition": acquisition, "processed_this_run": 0}
                _json(self._safe(job / "acquisition.json"), acquisition)
            self._acquisition_progress(job, phase="acquiring_packages", current_item=None,
                                       source_status=(acquisition or {}).get("status", "local_snapshot"))
            processed = 0
            for result in manifest["results"]:
                item_id = result["id"]
                if item_id not in selection["selected_ids"]:
                    continue
                if max_items is not None and processed >= max_items:
                    break
                full_bytes = None
                try:
                    if self._entry(item_id).exists():
                        if is_review_choice(manifest):
                            # Final status revalidates every retained package before completion.
                            continue
                        self._verify_entry(item_id, job_id, manifest, selection)
                        saved = progress_records.get(item_id, {})
                        if saved.get("state") != "admitted":
                            details = {key: value for key, value in saved.items()
                                       if key not in {"state", "reason"}}
                            self._progress(job, item_id, "admitted", **details)
                        self._acquisition_progress(job, phase="acquiring_packages", current_item=None,
                                                   current_package_bytes_verified=None,
                                                   current_package_bytes_total=None,
                                                   current_package_files_verified=None,
                                                   current_package_files_total=None)
                        continue
                    self._acquisition_progress(job, phase="planning_package", current_item=item_id)
                    if is_declaration(manifest):
                        self._admit_declaration(job_id, job, manifest, result, snapshot)
                        self._progress(job, item_id, "admitted")
                        self._acquisition_progress(job, phase="acquiring_packages", current_item=None,
                                                   current_package_bytes_verified=None,
                                                   current_package_bytes_total=None,
                                                   current_package_files_verified=None,
                                                   current_package_files_total=None)
                        processed += 1
                        continue
                    full_bytes = self._download(job, result, snapshot)
                    self._progress(job, item_id, "verified")
                    if isinstance(full_bytes, tuple) and len(full_bytes) == 2 and isinstance(full_bytes[1], dict):
                        plan = full_bytes[1]
                        self._acquisition_progress(job, phase="materializing_package", current_item=item_id,
                                                   current_package_bytes_verified=0,
                                                   current_package_bytes_total=plan["total_bytes"],
                                                   current_package_files_total=len(plan["files"]))
                    self._admit(job_id, job, manifest, selection, result, full_bytes, projection_directory)
                    self._progress(job, item_id, "admitted")
                    self._acquisition_progress(job, phase="acquiring_packages", current_item=None,
                                               current_package_bytes_verified=None,
                                               current_package_bytes_total=None,
                                               current_package_files_verified=None,
                                               current_package_files_total=None)
                except (OSError, ValueError, KeyError) as error:
                    details = {}
                    source_plan = getattr(error, "source_plan", None)
                    if (isinstance(full_bytes, tuple) and len(full_bytes) == 2
                            and isinstance(full_bytes[1], dict) and "files" in full_bytes[1]):
                        source_plan = full_bytes[1]
                    if isinstance(source_plan, dict):
                        details.update(content_identity=source_plan["source"]["tree_oid"],
                                       source_file_count=len(source_plan["files"]),
                                       source_bytes=source_plan["total_bytes"])
                    self._progress(job, item_id, "pending_content", str(error), **details)
                    self._acquisition_progress(job, phase="acquiring_packages", current_item=None,
                                               current_package_bytes_verified=None,
                                               current_package_bytes_total=None,
                                               current_package_files_verified=None,
                                               current_package_files_total=None,
                                               last_item=item_id, last_error=str(error))
                processed += 1
            remaining = any(not self._entry(item_id).exists() for item_id in selection["selected_ids"]
                            if item_id not in {row["id"] for row in manifest["exceptions"]})
            phase = "paused" if remaining and max_items is not None and processed >= max_items else "complete"
            self._acquisition_progress(job, phase="verifying_final", current_item=None)
            final_status = self._status_while_locked(job_id)
            if "acquisition_counts" in final_status:
                records = self._read_json(progress_path)
                changed = False
                for item in final_status["items"]:
                    saved = records.get(item["id"], {})
                    state = None
                    if item["package_configured"]:
                        state = "admitted"
                    elif item["state"] == "binding_mismatch" or (
                            item["state"] == "needs_content" and saved.get("state") in {"admitted", "verified"}):
                        state = item["state"]
                    if state is not None and (state != saved.get("state") or
                                              (state == "binding_mismatch" and item.get("reason") != saved.get("reason"))):
                        records[item["id"]] = {**{k: v for k, v in saved.items() if k not in {"state", "reason"}},
                                               "state": state, **({"reason": item["reason"]} if item.get("reason") else {})}
                        changed = True
                if changed:
                    _json(progress_path, records)
                phase = self._completion_phase(phase, final_status["acquisition_counts"])
            self._acquisition_progress(job, phase=phase, current_item=None)
        if "acquisition_progress" in final_status:
            final_status["acquisition_progress"].update(
                phase=phase,
                writer_active=self._writer_active())
        return {**final_status, "acquisition": acquisition, "processed_this_run": processed}

    def read(self, capability_id, capability_type):
        if capability_type not in {"skill", "expert"}:
            raise ValueError("only Skill and Expert supported")
        item_id = ("skills/" if capability_type == "skill" else "experts/") + _component(capability_id)
        # Lock across trust check and file read; a completed withdrawal blocks later reads.
        with self._locked(shared=True):
            metadata = self._read_json(self._entry(item_id) / "entry.json")
            _, manifest, selection = self._load(metadata["job_id"])
            if not selection["accepted"] or item_id not in selection["selected_ids"]:
                raise ValueError("maintainer trust withdrawn or item deselected")
            result, readable = self._verify_entry(item_id, metadata["job_id"], manifest, selection)
            body = "\n\n".join(readable[p] for p in sorted(readable))
            if is_declaration(manifest):
                receipt = self._read_json(self._entry(item_id) / "entry.json")
                return {"id": capability_id, "type": capability_type, "body": body, "files": readable,
                    "content_enabled": True, "filesystem_verified": True, "dependency_readiness": "unverified",
                    "execution_authorized": False, "source": "maintainer-release", "release_id": manifest["release_id"],
                    "manifest_digest": metadata["job_id"], "result_digest": digest(result),
                    "historical_assessment": {}, "maintainer_declaration": copy.deepcopy(result["declaration"]),
                    "historical_file_review_claimed": False, "trust_basis": "maintainer_declaration_not_certification",
                    "scope_note": result["declaration"]["note"],
                    "retained_file_count": len(receipt["acquisition_inventory"]), "readable_file_count": len(readable)}
            return {"id": capability_id, "type": capability_type, "body": body, "files": readable,
                    "content_enabled": True, "filesystem_verified": True, "dependency_readiness": "unverified",
                    "execution_authorized": False, "source": "maintainer-release", "release_id": manifest["release_id"],
                    "manifest_digest": metadata["job_id"], "result_digest": digest(result),
                    "historical_assessment": copy.deepcopy(result["historical"]["assessment"]),
                    "scope_note": result["binding"]["scope_note"],
                    "retained_file_count": len(result["binding"]["complete_files"]),
                    "readable_file_count": len(readable)}

    @staticmethod
    def _capability(value):
        description = value["historical_assessment"].get("genuine_core", "")
        if not isinstance(description, str):
            description = "Maintainer-reviewed scoped guidance"
        return VerifiedMaintainerCapability(
            id=value["id"], type=value["type"], name=value["id"], description=description,
            body=value["body"], asset_path=".maintainer-library/entries/" + ("skills/" if value["type"] == "skill" else "experts/") + value["id"],
            source="maintainer-release", source_id=value["manifest_digest"], trust_level="reviewed",
            version=value["release_id"], compatibility={"read_only_mcp": True, "read_only_mcp_scope": "universal"},
            readiness="unknown", execution_mode="mcp_guidance", catalog_origin="maintainer-release",
            permissions={"execution_authorized": False},
            source_metadata={"admission_kind": "maintainer_release_v1", "manifest_digest": value["manifest_digest"],
                             "result_digest": value["result_digest"], "dependency_readiness": "unverified",
                             "scope_note": value["scope_note"], "filesystem_verified": True,
                             "trust_basis": "current user-selected publisher result; not certification"})

    @classmethod
    def _card(cls, value, capability=None):
        return {**(capability or cls._capability(value)).to_catalog_dict(),
                **{k: v for k, v in value.items() if k not in {"body", "files", "historical_assessment"}}}

    def card(self, capability_id, capability_type=None):
        cards = []
        for kind in ([capability_type] if capability_type else ["skill", "expert"]):
            try:
                value = self.read(capability_id, kind)
            except AdmissionBusy:
                raise
            except (OSError, ValueError, KeyError, StopIteration):
                continue
            cards.append(self._card(value))
        if len(cards) != 1:
            raise ValueError("capability missing or ambiguous")
        return cards[0]

    def _live_values(self):
        for plural, kind in (("skills", "skill"), ("experts", "expert")):
            parent = self._safe(self.base / "entries" / plural)
            if not parent.exists():
                continue
            for entry in sorted(parent.iterdir()):
                try:
                    yield self.read(entry.name, kind)
                except AdmissionBusy:
                    raise
                except (OSError, ValueError, KeyError, StopIteration):
                    continue

    def capabilities(self):
        """Fresh verified snapshots for this plan; later typed reads revalidate again."""
        return [self._capability(value) for value in self._live_values()]

    @staticmethod
    def _matches_query(value, card, query):
        return query.casefold() in (value["id"] + " " + card["description"] + " " + value["body"]).casefold()

    def _candidate(self, value, query):
        capability = replace(self._capability(value), body="")
        card = self._card(value, capability)
        return SearchCandidate(capability, self._matches_query(value, card, query), card)

    def search(self, query="", *, types=None, domains=None, statuses=None, readiness=None, limit=20, _candidates=False):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("search limit must be 1..100")
        rows = []
        for value in self._live_values():
            candidate = self._candidate(value, query)
            card = candidate.card
            if types and card["type"] not in types:
                continue
            if domains and not set(domains).intersection(card["domains"]):
                continue  # Unknown domains are never invented from publisher prose.
            if statuses and card["catalog_status"] not in statuses:
                continue
            if readiness and card["readiness"] not in readiness:
                continue
            rows.append(candidate)
            if not query and len(rows) >= limit and not _candidates:
                break
        if _candidates:
            return rows
        return [row.card for row in rank_search(query, rows, limit, load_aliases(self.root))]
