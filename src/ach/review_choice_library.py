"""User-selected complete snapshots plus separately confirmed exports.

Review remarks are advisory, not an admission classifier. No source execution,
installation, host registration, or authenticated-human claim is made here.
"""
from __future__ import annotations

import copy
from concurrent.futures import Future
from contextvars import ContextVar
from dataclasses import replace
import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import unicodedata
from urllib.parse import urlparse, unquote

from . import discovery_cache
from . import reviewed_library as _reviewed_library
from .local_git_source import FileUnlinkedDuringRead, MAX_OBJECT_BYTES, read_regular, safe_path
from .review_package_source import (preview_package, materialize_package, verify_package,
                                   copy_verified_package, validate_plan, validate_transfer_slots,
                                   _transfer_slot)
from .maintainer_declarations import entry_path
from .maintainer_library import HostDecision, MaintainerLibrary, _UNSET
from .maintainer_results import digest
from .importer.workbuddy import package_metadata
from .resolver import matches_purpose_query
from .semantic import entry_keywords, searchable_description
from .review_catalog import is_review_choice
from .reviewed_library import _component, _json
from .source_capacity import SourceBudget


# Supplemental public names belong to the exact verified entry, never a reused ID.
_SOURCE_NAMES = json.loads(files("ach").joinpath("resources/source-names.json").read_text(encoding="utf-8"))


_ACTIVE_REVIEW_CHOICE_QUERY = ContextVar("ach_review_choice_query", default=None)


_BACKGROUND_FAILURE_MESSAGES = {
    "source_override_refused": "固定来源不能替换为本地目录。",
    "invalid_source_options": "本地来源不能使用远程下载方式。",
    "writer_busy": "已有写入任务，请稍后检查进度。",
    "local_io_failure": "本地读写失败，请检查磁盘和权限。",
    "unexpected_failure": "后台任务异常停止，请检查服务状态。",
}


def acquisition_failure_details(reason):
    if reason not in _BACKGROUND_FAILURE_MESSAGES:
        raise ValueError("unknown background failure reason")
    return {"state": "failed", "reason": reason, "message": _BACKGROUND_FAILURE_MESSAGES[reason]}


def acquisition_recovery_token(job_id, run, failure=None):
    """Bind an explicit recovery request to the observed persisted attempt."""
    return digest({"job_id": job_id, "acquisition": run, "worker_failure": failure})


class _PackageCapacityError(ValueError):
    def __init__(self, message, source_plan):
        super().__init__(message)
        self.source_plan = source_plan


class ReviewChoiceLibrary(MaintainerLibrary):
    """Isolated storage; old strict/declaration jobs are never reinterpreted."""

    def __init__(self, root, *, consent_handler=None, source_transport=None, package_limits=None):
        super().__init__(root, consent_handler=consent_handler, source_transport=source_transport)
        self.base = self.root / ".review-choice-library"
        self._discovery = None
        self._discovery_lock = threading.Lock()
        self._source_lock = threading.Lock()
        self._source_checks = {}
        self.package_limits = dict(package_limits or {})
        allowed = {"max_files", "max_package_bytes", "max_file_bytes"}
        if set(self.package_limits) - allowed or any(type(v) is not int or v < 1 for v in self.package_limits.values()):
            raise ValueError("positive explicitly configured package limits required")

    def _decision(self, request):
        request = copy.deepcopy(request)
        if request.get("operation") == "choose_maintainer_release":
            request["meaning"] = ("Select the listed assets, including any review remarks, to retain their complete "
                                  "fixed-source package files in the managed directory. MCP exposes primary guidance only. "
                                  "No external export, dependency installation, execution or host registration is authorized.")
            request["scope"] = "complete_package"
            request["mode"] = "review_choice"
        elif request.get("operation") == "withdraw_maintainer_release":
            request["meaning"] = ("Stop subsequent ACH guidance reads and exports from this source release and its derived V2 versions; "
                                  "preserve managed files and choice history. "
                                  "Previously copied external files cannot be recalled.")
        return super()._decision(request)

    def choose(self, manifest, **kwargs):
        if not is_review_choice(manifest):
            raise ValueError("review-choice manifest required; legacy modes are unchanged")
        return super().choose(manifest, **kwargs)

    def resume(self, job_id, *, local_repository=None, projection_directory=None, max_items=None, fetch_remote=False):
        if projection_directory is not None:
            raise ValueError("review choice retains complete fixed-source packages; projection override is not supported")
        return super().resume(job_id, local_repository=local_repository, max_items=max_items,
                              fetch_remote=fetch_remote)

    def _load(self, job_id):
        value = super()._load(job_id)
        if not is_review_choice(value[1]):
            raise ValueError("review-choice manifest required")
        return value

    def background_lock(self, job_id):
        self._job(job_id)
        return _reviewed_library.ReviewedLibrary(self.root)._locked("background-" + job_id + ".lock")

    def _background_active(self, job_id):
        self._job(job_id)
        return self._lock_active(self.inbox.base / ("background-" + job_id + ".lock"))

    def _background_failure_path(self, job_id, attempt_id):
        if not isinstance(attempt_id, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt_id):
            raise ValueError("invalid background attempt ID")
        return self._safe(self._job(job_id) / "worker-failures" / (attempt_id + ".json"))

    def _read_live_json(self, path):
        if not path.exists():
            return {}
        # shortcut: eight consecutive replacements fail; coordinate snapshots if this recurs.
        for attempt in range(8):
            try:
                return self._read_json(path)
            except FileUnlinkedDuringRead:
                if attempt == 7:
                    raise

    def record_background_failure(self, job_id, attempt_id, reason, *, observed_run=None):
        acquisition_failure_details(reason)
        path = self._background_failure_path(job_id, attempt_id)
        run = observed_run
        if run is None:
            progress = self._safe(self._job(job_id) / "progress.json")
            run = self._read_live_json(progress).get("_acquisition", {})
        if run.get("attempt_id") != attempt_id or run.get("writer_attempt") != attempt_id:
            return False
        _json(path, {"schema": "ach.background-failure/1", "job_id": job_id,
                     "attempt_id": attempt_id, "reason": reason,
                     "run_binding": acquisition_recovery_token(job_id, run)})
        return True

    def _background_failure(self, job_id, run):
        attempt_id = run.get("attempt_id")
        if not isinstance(attempt_id, str) or not re.fullmatch(r"[0-9a-f]{32}", attempt_id):
            return None
        if run.get("writer_attempt") != attempt_id:
            return None
        path = self._background_failure_path(job_id, attempt_id)
        if not path.exists():
            return None
        value = self._read_json(path)
        if (not isinstance(value, dict) or set(value) != {"schema", "job_id", "attempt_id", "reason", "run_binding"}
                or value["schema"] != "ach.background-failure/1" or value["job_id"] != job_id
                or value["attempt_id"] != attempt_id):
            raise ValueError("background failure receipt mismatch")
        if value["run_binding"] != acquisition_recovery_token(job_id, run):
            return None
        return acquisition_failure_details(value["reason"])

    def _version_entry(self, version_id, item_id):
        if not isinstance(version_id, str) or re.fullmatch(r"[0-9a-f]{64}", version_id) is None:
            raise ValueError("invalid capability version ID")
        plural, identifier = item_id.split("/", 1)
        if plural not in {"skills", "experts"}:
            raise ValueError("typed capability ID required")
        _component(identifier)
        return self._safe(self.base / "versions" / version_id / "entries" / plural / identifier)

    def _active_state(self):
        path = self._safe(self.base / "active.json")
        if not path.exists():
            return {"schema": "ach.review-choice-active/1", "items": {}, "events": []}
        value = self._read_json(path)
        if (not isinstance(value, dict) or set(value) != {"schema", "items", "events"}
                or value["schema"] != "ach.review-choice-active/1"
                or not isinstance(value["items"], dict) or not isinstance(value["events"], list)):
            raise ValueError("active capability map is malformed")
        for item_id, version_id in value["items"].items():
            parts = item_id.split("/") if isinstance(item_id, str) else []
            if (len(parts) != 2 or parts[0] not in {"skills", "experts"}
                    or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,127}", parts[1]) is None
                    or not isinstance(version_id, str)
                    or re.fullmatch(r"[0-9a-f]{64}", version_id) is None):
                raise ValueError("active capability map binding is invalid")
        previous = None
        replayed = {}
        for index, event in enumerate(value["events"]):
            if not isinstance(event, dict) or set(event) != {
                    "sequence", "item_id", "operation", "previous_version_id", "version_id",
                    "host_event_id", "confirmation_source", "previous", "digest"}:
                raise ValueError("active capability history is malformed")
            body = {key: field for key, field in event.items() if key != "digest"}
            if (event["sequence"] != index or event["previous"] != previous
                    or digest(body) != event["digest"]):
                raise ValueError("active capability history changed")
            parts = event["item_id"].split("/") if isinstance(event["item_id"], str) else []
            if (len(parts) != 2 or parts[0] not in {"skills", "experts"}
                    or re.fullmatch(r"[a-z0-9][a-z0-9-]{0,127}", parts[1]) is None
                    or event["operation"] not in {"activate", "rollback"}
                    or not isinstance(event["version_id"], str)
                    or re.fullmatch(r"[0-9a-f]{64}", event["version_id"]) is None
                    or not isinstance(event["host_event_id"], str) or not event["host_event_id"]
                    or event["confirmation_source"] != "mcp_elicitation_host_submitted"):
                raise ValueError("active capability history binding is invalid")
            item_id = event["item_id"]
            if item_id not in replayed:
                replayed[item_id] = event["previous_version_id"]
            if (event["previous_version_id"] != replayed[item_id]
                    or (event["previous_version_id"] is not None
                        and re.fullmatch(r"[0-9a-f]{64}", event["previous_version_id"]) is None)):
                raise ValueError("active capability history previous pointer changed")
            replayed[item_id] = event["version_id"]
            previous = event["digest"]
        if replayed != value["items"]:
            raise ValueError("active capability map differs from its change history")
        return value

    def _current_version(self, item_id, state=None):
        state = state or self._active_state()
        if item_id in state["items"]:
            return state["items"][item_id]
        path = self._safe(self._entry(item_id) / "entry.json")
        if not path.exists():
            return None
        receipt = self._read_json(path)
        job_id = receipt.get("job_id")
        if not isinstance(job_id, str) or re.fullmatch(r"[0-9a-f]{64}", job_id) is None:
            raise ValueError("legacy capability receipt has no fixed version binding")
        return job_id

    def _write_active(self, item_id, version_id, *, expected_version_id, operation, decision):
        if (not isinstance(decision, HostDecision) or decision.accepted is not True
                or decision.source != "mcp_elicitation_host_submitted"):
            raise ValueError("central version change requires a fresh host-submitted confirmation")
        state = self._active_state()
        current = self._current_version(item_id, state)
        if current != expected_version_id:
            raise ValueError("active version changed since preview")
        items = dict(state["items"])
        items[item_id] = version_id
        body = {"sequence": len(state["events"]), "item_id": item_id, "operation": operation,
                "previous_version_id": current, "version_id": version_id,
                "host_event_id": decision.event_id, "confirmation_source": decision.source,
                "previous": state["events"][-1]["digest"] if state["events"] else None}
        events = [*state["events"], {**body, "digest": digest(body)}]
        active_path = self._safe(self.base / "active.json")
        _reviewed_library._mkdirs_durable(active_path.parent)
        _json(active_path, {"schema": "ach.review-choice-active/1", "items": items, "events": events})
        _reviewed_library._fsync_directory(active_path.parent)
        return {"active_version_id": version_id, "previous_version_id": current}

    def _verify_version(self, version_id, item_id):
        target = self._version_entry(version_id, item_id)
        receipt = self._read_json(target / "entry.json")
        expected = {"schema", "version_id", "update_id", "job_id", "item_id", "result_digest",
                    "source_repository", "source_verified_at_acquisition", "source_plan",
                    "acquisition_inventory", "entry_path", "guidance_unavailable_reason",
                    "trust_basis", "review_status", "old_review_inherited", "execution_authorized",
                    "host_event_id", "selection_digest"}
        if (not isinstance(receipt, dict) or set(receipt) != expected
                or receipt["schema"] != "ach.capability-version/1"
                or receipt["version_id"] != version_id or receipt["update_id"] != version_id
                or receipt["item_id"] != item_id
                or receipt["trust_basis"] != "fresh_host_confirmation_for_fixed_v2_guidance"
                or receipt["review_status"] != "unreviewed"
                or receipt["old_review_inherited"] is not False
                or receipt["execution_authorized"] is not False):
            raise ValueError("capability version receipt mismatch")
        trust = self._read_json(target / "trust.json")
        if not isinstance(trust, dict) or set(trust) != {"events"} or not isinstance(trust["events"], list) or len(trust["events"]) != 1:
            raise ValueError("capability version confirmation missing")
        event = trust["events"][0]
        if (not isinstance(event, dict) or set(event) != {
                "sequence", "host_event_id", "confirmation_source", "update_id", "item_id",
                "source", "accepted", "review_status", "old_review_inherited",
                "execution_authorized", "previous", "digest"}):
            raise ValueError("capability version confirmation malformed")
        body = {key: value for key, value in event.items() if key != "digest"}
        if (event["sequence"] != 0 or event["previous"] is not None or digest(body) != event["digest"]
                or event["host_event_id"] != receipt.get("host_event_id")
                or event["confirmation_source"] != "mcp_elicitation_host_submitted"
                or event["update_id"] != version_id or event["item_id"] != item_id
                or event["source"] != receipt["source_verified_at_acquisition"]
                or event["accepted"] is not True or event["review_status"] != "unreviewed"
                or event["old_review_inherited"] is not False or event["execution_authorized"] is not False):
            raise ValueError("capability version confirmation binding changed")
        from .source_updates import ReviewChoiceSourceUpdates
        candidate = ReviewChoiceSourceUpdates(self).candidate(version_id, item_id)
        result, plan = candidate["result"], candidate["plan"]
        selection = {"update_id": version_id, "item_id": item_id,
                     "source": candidate["source"], "review_status": "unreviewed",
                     "old_review_inherited": False, "execution_authorized": False}
        if (receipt["job_id"] != candidate["job_id"]
                or receipt["source_repository"] != candidate["source"]["repository"]
                or receipt["source_verified_at_acquisition"] != plan["source"]
                or receipt["source_plan"] != plan
                or receipt["result_digest"] != digest(result)
                or receipt["selection_digest"] != digest(selection)):
            raise ValueError("capability version source binding changed")
        validate_plan(plan)
        directory = self._safe(target / "complete")
        full = verify_package(directory, plan)
        if full != receipt["acquisition_inventory"]:
            raise ValueError("capability version bytes or modes changed")
        guide, text, reason = self._guidance(result, directory, plan)
        if (guide != receipt["entry_path"]
                or reason != receipt["guidance_unavailable_reason"]):
            raise ValueError("capability version guidance binding changed")
        return candidate, receipt, directory, ({guide: text} if guide is not None else {})

    def _verify_installed_version(self, version_id, item_id):
        version_entry = self._version_entry(version_id, item_id)
        if (version_entry / "entry.json").exists():
            return self._verify_version(version_id, item_id)
        legacy_entry = self._safe(self._entry(item_id) / "entry.json")
        if not legacy_entry.exists():
            raise ValueError("capability version is not installed")
        receipt = self._read_json(legacy_entry)
        if receipt.get("job_id") != version_id:
            raise ValueError("capability version belongs to another typed ID")
        _, manifest, selection = self._load(version_id)
        if not selection["accepted"] or item_id not in selection["selected_ids"]:
            raise ValueError("capability version was withdrawn or deselected")
        result, package_receipt, directory, guidance = self._verify_complete(
            item_id, version_id, manifest, selection)
        return {"result": result, "manifest": manifest}, package_receipt, directory, guidance

    def preview_version_change(self, item_id, target_version_id, *, operation="activate",
                               update_id=None, expected_active_version=None):
        if operation not in {"activate", "rollback"}:
            raise ValueError("version operation must be activate or rollback")
        if (not isinstance(item_id, str) or item_id.count("/") != 1
                or item_id.split("/", 1)[0] not in {"skills", "experts"}):
            raise ValueError("typed capability ID required")
        plural, identifier = item_id.split("/", 1)
        _component(identifier)
        if not isinstance(target_version_id, str) or re.fullmatch(r"[0-9a-f]{64}", target_version_id) is None:
            raise ValueError("fixed target version ID required")
        if update_id is not None and (not isinstance(update_id, str)
                                      or re.fullmatch(r"[0-9a-f]{64}", update_id) is None):
            raise ValueError("fixed source update ID required")
        state = self._active_state()
        current = self._current_version(item_id, state)
        if expected_active_version is not None and current != expected_active_version:
            raise ValueError("active version changed since preview")
        if current == target_version_id:
            raise ValueError("target version is already active")
        target = self._version_entry(target_version_id, item_id)
        if (target / "entry.json").exists():
            _, receipt, _, guidance = self._verify_version(target_version_id, item_id)
            if update_id is not None and update_id != target_version_id:
                raise ValueError("target version does not belong to the selected source update")
            source = {"repository": receipt["source_repository"],
                      "commit": receipt["source_verified_at_acquisition"]["commit"],
                      "tree_oid": receipt["source_verified_at_acquisition"]["tree_oid"]}
            review_status = "unreviewed"
        elif operation == "activate" and target_version_id == update_id:
            from .source_updates import ReviewChoiceSourceUpdates
            candidate = ReviewChoiceSourceUpdates(self).candidate(
                target_version_id, item_id, require_v1_choice=True)
            if not candidate["plan"]["files"]:
                raise ValueError("V2 capability has no readable guidance")
            source = candidate["source"]
            review_status = "unreviewed"
        else:
            # Rollback can target a fixed, already selected V1 release. A prepared
            # source update is never enough to establish rollback eligibility.
            _, receipt, _, _ = self._verify_installed_version(target_version_id, item_id)
            if update_id is not None:
                from .source_updates import ReviewChoiceSourceUpdates
                record = ReviewChoiceSourceUpdates(self)._read_record(update_id)
                if (record["job_id"] != target_version_id
                        or record["source"]["repository"] != receipt.get("source_repository",
                            record["source"]["repository"])):
                    raise ValueError("rollback target does not match the selected source update")
            source = {"repository": receipt.get("source_repository"),
                      "commit": receipt.get("source_verified_at_acquisition", {}).get("commit"),
                      "tree_oid": receipt.get("source_verified_at_acquisition", {}).get("tree_oid")}
            review_status = "recorded"
        if operation == "rollback" and not (self._version_entry(target_version_id, item_id) / "entry.json").exists():
            # A legacy package is eligible only when its own selection and bytes still verify.
            self._verify_installed_version(target_version_id, item_id)
        if self._active_state() != state:
            raise ValueError("active capability versions changed during preview")
        return {"status": "confirmation_required", "item_id": item_id,
                "capability_id": identifier, "capability_type": "skill" if plural == "skills" else "expert",
                "operation": operation, "update_id": update_id,
                "current_version_id": current, "target_version_id": target_version_id,
                "source": source, "review_status": review_status,
                "old_review_inherited": False, "execution_authorized": False,
                "loads_or_executes_source_code": False, "updates_only_this_typed_id": True,
                "previous_task_bindings_unchanged": True,
                "rollback_recalls_external_effects": False}

    def _store_candidate_version(self, preview, decision):
        if (not isinstance(decision, HostDecision) or decision.accepted is not True
                or decision.source != "mcp_elicitation_host_submitted"):
            raise ValueError("V2 admission requires a fresh host-submitted confirmation")
        update_id, item_id = preview["update_id"], preview["item_id"]
        from .source_updates import ReviewChoiceSourceUpdates
        candidate = ReviewChoiceSourceUpdates(self).candidate(
            update_id, item_id, require_v1_choice=True)
        result, plan = candidate["result"], candidate["plan"]
        target = self._version_entry(update_id, item_id)
        if (target / "entry.json").exists():
            self._verify_version(update_id, item_id)
            return
        staging = self._safe(self.base / "staging")
        _reviewed_library._mkdirs_durable(staging)
        with tempfile.TemporaryDirectory(prefix="version-", dir=staging) as temporary:
            entry = Path(temporary) / "entry"
            entry.mkdir(mode=0o700)
            complete = entry / "complete"
            complete.mkdir(mode=0o700)
            full = materialize_package(candidate["snapshot"], plan, complete, resume=False)
            if verify_package(complete, plan) != full:
                raise ValueError("staged V2 package differs from the fixed source")
            guide, _, reason = self._guidance(result, complete, plan)
            if guide is None:
                raise ValueError("V2 capability has no readable guidance")
            selection = {"update_id": update_id, "item_id": item_id,
                         "source": candidate["source"], "review_status": "unreviewed",
                         "old_review_inherited": False, "execution_authorized": False}
            event_body = {"sequence": 0, "host_event_id": decision.event_id,
                          "confirmation_source": decision.source, "update_id": update_id,
                          "item_id": item_id, "source": plan["source"], "accepted": True,
                          "review_status": "unreviewed", "old_review_inherited": False,
                          "execution_authorized": False, "previous": None}
            _json(entry / "trust.json", {"events": [{**event_body, "digest": digest(event_body)}]})
            _json(entry / "entry.json", {
                "schema": "ach.capability-version/1", "version_id": update_id,
                "update_id": update_id, "job_id": candidate["job_id"], "item_id": item_id,
                "result_digest": digest(result), "source_repository": candidate["source"]["repository"],
                "source_verified_at_acquisition": plan["source"], "source_plan": plan,
                "acquisition_inventory": full, "entry_path": guide,
                "guidance_unavailable_reason": reason,
                "trust_basis": "fresh_host_confirmation_for_fixed_v2_guidance",
                "review_status": "unreviewed", "old_review_inherited": False,
                "execution_authorized": False, "host_event_id": decision.event_id,
                "selection_digest": digest(selection),
            })
            _reviewed_library._fsync_directory_tree(entry)
            _reviewed_library._mkdirs_durable(self._safe(target.parent))
            if target.exists():
                raise ValueError("concurrent capability version exists; overwrite refused")
            os.rename(entry, target)
            _reviewed_library._fsync_directory(staging)
            _reviewed_library._fsync_directory(target.parent)

    def commit_version_change(self, preview, decision):
        """Apply one previewed pointer change after ReleaseSession elicits approval."""
        if not isinstance(preview, dict) or preview.get("status") != "confirmation_required":
            raise ValueError("bound capability version preview required")
        item_id = preview["item_id"]
        target_version_id = preview["target_version_id"]
        with self._locked():
            current = self._current_version(item_id)
            if current != preview["current_version_id"]:
                raise ValueError("active version changed since preview")
            target = self._version_entry(target_version_id, item_id)
            if (target / "entry.json").exists():
                self._verify_version(target_version_id, item_id)
            elif preview["operation"] == "activate":
                self._store_candidate_version(preview, decision)
                self._verify_version(target_version_id, item_id)
            else:
                self._verify_installed_version(target_version_id, item_id)
            if (target / "entry.json").exists():
                # A prior attempt may have renamed a complete candidate, then
                # failed to sync its final parent. Re-sync it before activation.
                if self.base not in target.parents:
                    raise ValueError("version directory is outside the review-choice library")
                _reviewed_library._fsync_directory_tree(target)
                directory = target.parent
                while directory != self.base:
                    if self.base not in directory.parents:
                        raise ValueError("version directory parent is outside the review-choice library")
                    _reviewed_library._fsync_directory(directory)
                    directory = directory.parent
                _reviewed_library._fsync_directory(self.base)
            state_change = self._write_active(
                item_id, target_version_id, expected_version_id=current,
                operation=preview["operation"], decision=decision)
        return {"status": "choice_recorded", "changed": True, **state_change,
                "item_id": item_id, "execution_authorized": False,
                "old_review_inherited": False,
                "rollback_recalls_external_effects": False}

    def versions(self, capability_id, capability_type):
        if capability_type not in {"skill", "expert"}:
            raise ValueError("only Skill and Expert supported")
        item_id = ("skills/" if capability_type == "skill" else "experts/") + _component(capability_id)
        state = self._active_state()
        current = self._current_version(item_id, state)
        versions = []
        legacy = self._safe(self._entry(item_id) / "entry.json")
        if legacy.exists():
            try:
                version_id = self._read_json(legacy).get("job_id")
                _, receipt, _, guidance = self._verify_installed_version(version_id, item_id)
                _, manifest, _ = self._load(version_id)
                versions.append({"version_id": version_id, "manifest_digest": version_id,
                                 "source": manifest["source"], "declared_version": self.read(
                                     capability_id, capability_type, manifest_digest=version_id).get("version"),
                                 "review_status": "recorded", "old_review_inherited": False,
                                 "available": True, "guidance_available": bool(guidance),
                                 "active": current == version_id, "execution_authorized": False})
            except (OSError, ValueError, KeyError, StopIteration) as error:
                versions.append({"version_id": self._read_json(legacy).get("job_id"),
                                 "available": False, "active": current == self._read_json(legacy).get("job_id"),
                                 "reason": str(error), "execution_authorized": False})
        versions_root = self._safe(self.base / "versions")
        if versions_root.exists():
            for folder in sorted(versions_root.iterdir()):
                target = self._version_entry(folder.name, item_id)
                if not (target / "entry.json").exists():
                    continue
                try:
                    candidate, receipt, _, guidance = self._verify_version(folder.name, item_id)
                    versions.append({"version_id": folder.name, "manifest_digest": folder.name,
                                     "source": candidate["source"],
                                     "declared_version": self.read(capability_id, capability_type,
                                                                    manifest_digest=folder.name).get("version"),
                                     "review_status": "unreviewed", "old_review_inherited": False,
                                     "available": True, "guidance_available": bool(guidance),
                                     "active": current == folder.name, "execution_authorized": False})
                except (OSError, ValueError, KeyError, StopIteration) as error:
                    versions.append({"version_id": folder.name, "available": False,
                                     "active": current == folder.name, "reason": str(error),
                                     "execution_authorized": False})
        if not versions:
            raise ValueError("capability has no verified installed versions")
        if self._active_state() != state:
            raise ValueError("active capability versions changed during query")
        return {"capability_id": capability_id, "capability_type": capability_type,
                "active_version_id": current, "versions": versions,
                "execution_authorized": False}

    @staticmethod
    def _guidance(result, directory, plan):
        # Lazy primary-entry/metadata reads only; binary attachments never enter MCP.
        class GuidanceFiles(dict):
            def __getitem__(self, path):
                if path not in self:
                    raise KeyError(path)
                raw, _ = read_regular(directory, path, 8_000_000)
                return raw
        contents = GuidanceFiles((f["path"], None) for f in plan["files"])
        try:
            path = entry_path(result, contents)
            return path, contents[path].decode("utf-8"), None
        except (OSError, ValueError, KeyError, TypeError) as error:
            return None, None, str(error)

    @staticmethod
    def _bound_source(result, plan):
        actual = plan["source"]
        if (plan["package_id"] != result["id"] or actual.get("commit") != result["source"]["commit"]
                or (result["source"].get("tree_oid") is not None
                    and actual.get("tree_oid") != result["source"]["tree_oid"])):
            raise ValueError("fixed Git package tree differs from review choice")

    def _download(self, job, result, snapshot):
        # Enumerate the entire fixed-commit asset and capacity before any write.
        try:
            plan = preview_package(snapshot, result["id"], **self.package_limits)
        except ValueError as error:
            if "capacity" in str(error).lower() and self.package_limits:
                try:
                    diagnostic_plan = preview_package(snapshot, result["id"])
                except ValueError:
                    raise error
                raise _PackageCapacityError(str(error), diagnostic_plan) from None
            raise
        self._bound_source(result, plan)
        return snapshot, plan

    def _admit(self, job_id, job, manifest, selection, result, full_bytes, projection_directory):
        snapshot, plan = full_bytes
        self._bound_source(result, plan)
        target = self._entry(result["id"])
        if target.exists():
            self._verify_entry(result["id"], job_id, manifest, selection)
            return
        staging = self._safe(self.base / "staging")
        stage_parent = self._safe(staging / job_id)
        stage_parent.mkdir(parents=True, exist_ok=True)
        stage = self._safe(stage_parent / digest({"job_id": job_id, "item_id": result["id"]}))
        marker = {"schema": "ach.review-choice-stage/1", "job_id": job_id,
                  "item_id": result["id"], "result_digest": digest(result),
                  "plan_digest": digest(plan)}
        if not stage.exists():
            stage.mkdir(mode=0o700)
        marker_path = self._safe(stage / "stage.json")
        if marker_path.exists():
            if self._read_json(marker_path) != marker:
                raise ValueError("staging identity differs from fixed job, asset or package plan")
        else:
            if any(stage.iterdir()):
                raise ValueError("unmarked staging directory refused; contents preserved")
            _json(marker_path, marker)
        entry = self._safe(stage / "entry")
        if entry.exists():
            if entry.is_symlink() or not entry.is_dir() or entry.resolve() != entry:
                raise ValueError("noncanonical staging entry refused")
            complete = self._safe(entry / "complete")
            allowed = {"complete", "entry.json"}
            if plan["files"]:
                expected_transfer_dir, _ = _transfer_slot(complete, plan["files"][0])
                allowed.add(expected_transfer_dir.name)
            if any(path.name not in allowed for path in entry.iterdir()):
                raise ValueError("unexpected staging entry content refused")
            validate_transfer_slots(complete, plan)
        else:
            entry.mkdir(mode=0o700)
        complete = self._safe(entry / "complete")
        if not complete.exists():
            complete.mkdir(mode=0o700)
        self._progress(job, result["id"], "materializing_package",
                       content_identity=plan["source"]["tree_oid"],
                       source_file_count=len(plan["files"]), source_bytes=plan["total_bytes"])

        def report_file_progress(progress):
            self._acquisition_progress(job, phase="materializing_package", current_item=result["id"],
                                       current_package_bytes_verified=progress["bytes_verified"],
                                       current_package_bytes_total=progress["total_bytes"],
                                       current_package_files_verified=progress["files_verified"],
                                       current_package_files_total=progress["total_files"])

        full = materialize_package(snapshot, plan, complete, resume=True, progress=report_file_progress)
        if verify_package(complete, plan) != full:
            raise ValueError("staged complete package differs from fixed source")
        guide, _, reason = self._guidance(result, complete, plan)
        receipt = {
            "schema": "ach.review-choice-receipt/1", "job_id": job_id,
            "item_id": result["id"], "result_digest": digest(result),
            "source_repository": manifest["source"]["repository"],
            "source_verified_at_acquisition": plan["source"], "source_plan": plan,
            "acquisition_inventory": full, "entry_path": guide,
            "guidance_unavailable_reason": reason,
            "trust_basis": "user_selected_review_catalog_not_certification",
        }
        receipt_path = self._safe(entry / "entry.json")
        if receipt_path.exists():
            if self._read_json(receipt_path) != receipt:
                raise ValueError("staged receipt differs from verified source; contents preserved")
        else:
            _json(receipt_path, receipt)
        self._safe(target.parent).mkdir(parents=True, exist_ok=True)
        if self._safe(target).exists():
            raise ValueError("concurrent package exists; overwrite refused")
        os.rename(entry, target)

    def preflight(self, job_id):
        """Read disk and policy limits without network access or directory creation."""
        _, manifest, selection = self._load(job_id)
        return self._preflight(job_id, manifest, selection)

    def _preflight(self, job_id, manifest, selection):
        if manifest["source"]["repository"].startswith("file:"):
            capacity = {"status": "local_source", "expected_wire_bytes": None,
                        "expected_wire_bytes_status": "not_applicable_to_local_source"}
        else:
            capacity = SourceBudget.preview(self._safe(self.base / "sources"))
        return {"job_id": job_id, "source_commit": manifest["source"]["commit"],
                "source_repository": manifest["source"]["repository"],
                "selected_total": len(selection["selected_ids"]),
                "source_acquisition_capacity": capacity,
                "package_limits": {"max_files": 10000, "max_package_bytes": 512 * 1024 * 1024,
                                   "max_file_bytes": 128 * 1024 * 1024, **self.package_limits}}

    def _progress_counts(self, manifest, selection, records, acquisition):
        exceptions = {item["id"]: item for item in manifest["exceptions"]}
        counts = {outcome: 0 for outcome in ("success", "pending_retry", "restricted", "failed")}
        admitted = 0
        for item_id in selection["selected_ids"]:
            saved = records.get(item_id, {})
            exception = exceptions.get(item_id)
            state = exception["state"] if exception else saved.get("state", "needs_content")
            reason = exception["reason"] if exception else saved.get("reason")
            if not selection["accepted"]:
                state, reason = "trust_not_active", None
            configured = state == "admitted"
            admitted += configured
            counts[self._acquisition_outcome({"package_configured": configured,
                                              "state": state, "reason": reason}, saved, acquisition)] += 1
        return counts, admitted

    @staticmethod
    def _completion_phase(phase, counts):
        if phase != "complete":
            return phase
        if counts["pending_retry"]:
            return "waiting_for_retry"
        if counts["failed"]:
            return "completed_with_errors"
        if counts["restricted"]:
            return "complete_with_restrictions"
        return phase

    def progress(self, job_id):
        """Read only persisted progress; package/filesystem completion is not revalidated."""
        job, manifest, selection = self._load(job_id)
        path = self._safe(job / "progress.json")
        records = self._read_live_json(path)
        run = records.get("_acquisition", {})
        acquisition_path = self._safe(job / "acquisition.json")
        acquisition = self._read_live_json(acquisition_path)
        active_phases = {"scheduled", "preparing_source", "reading_local_snapshot", "fetching_snapshot",
                         "verifying_snapshot", "acquiring_packages", "planning_package",
                         "materializing_package", "verifying_final"}
        writer_active = self._writer_active()
        background_active = self._background_active(job_id)
        if writer_active is False and background_active is False and run.get("phase") in active_phases:
            latest = self._read_live_json(path)
            if latest != records:
                records, run = latest, latest.get("_acquisition", {})
                acquisition = self._read_live_json(acquisition_path)
                writer_active = self._writer_active()
                background_active = self._background_active(job_id)
        counts, admitted = self._progress_counts(manifest, selection, records, acquisition)
        fallback = "progress_metadata_unavailable" if any(i in records for i in selection["selected_ids"]) else "not_started"
        phase = run.get("phase", fallback)
        interrupted_phase = phase if phase in active_phases and writer_active is False and background_active is False else None
        if interrupted_phase:
            phase = "interrupted"
        elif phase in active_phases and writer_active is not True and background_active is not True and (writer_active is None or background_active is None):
            phase = "activity_unknown"
        phase = self._completion_phase(phase, counts)
        failure = self._background_failure(job_id, run)
        if failure is not None and writer_active is False and background_active is False:
            phase, interrupted_phase = "worker_failed", None
        if not selection["accepted"]:
            phase, interrupted_phase = "selection_inactive", None
        current_item = run.get("current_item")
        if current_item not in selection["selected_ids"]:
            current_item = None
        result = {"job_id": job_id, "filesystem_verified": False,
                "counts_basis": "persisted_acquisition_progress_not_revalidated",
                "selected_total": len(selection["selected_ids"]),
                "acquisition_counts": counts,
                "acquisition_progress": {
                    "phase": phase, "interrupted_phase": interrupted_phase,
                    "writer_active": writer_active, "background_active": background_active,
                    "current_item": current_item, "attempt_id": run.get("attempt_id"),
                    "writer_attempt": run.get("writer_attempt"),
                    "packages_total": len(selection["selected_ids"]),
                    "packages_verified": admitted,
                    "current_package_bytes_verified": run.get("current_package_bytes_verified"),
                    "current_package_bytes_total": run.get("current_package_bytes_total"),
                    "current_package_files_verified": run.get("current_package_files_verified"),
                    "current_package_files_total": run.get("current_package_files_total"),
                    "source_status": run.get("source_status"), "last_item": run.get("last_item"),
                    "last_error": run.get("last_error"),
                },
                "acquisition_preflight": self._preflight(job_id, manifest, selection)}
        if failure is not None and writer_active is False and background_active is False:
            result["background_worker"] = failure
        if writer_active is False and background_active is False and phase not in {"not_started", "complete", "selection_inactive"}:
            result["recovery_token"] = acquisition_recovery_token(job_id, run, failure)
        return result

    def _verified_remote(self, manager):
        """Overlap only the identical fixed-source check. Never reuse a completed read."""
        before = self._observe_query_source(manager.cache, manager)
        with self._source_lock:
            pending = self._source_checks.get(manager.key)
            if pending is None:
                pending = self._source_checks[manager.key] = Future()
                leader = True
            else:
                leader = False
        if leader:
            try:
                snapshot, _ = manager.acquire(allow_fetch=False)
                if self._observe_query_source(manager.cache, manager) != before:
                    raise ValueError("review-choice source changed during verification")
            except BaseException as error:
                pending.set_exception(error)
                raise
            else:
                pending.set_result((snapshot, before))
            finally:
                with self._source_lock:
                    del self._source_checks[manager.key]
        snapshot, verified = pending.result()
        if verified != before or self._observe_query_source(manager.cache, manager) != before:
            raise ValueError("review-choice source changed during verification")
        return snapshot

    def _verify_complete(self, item_id, job_id, manifest, selection):
        if not selection["accepted"] or item_id not in selection["selected_ids"]:
            raise ValueError("review choice withdrawn or item deselected")
        result = next(r for r in manifest["results"] if r["id"] == item_id)
        target = self._entry(item_id)
        receipt = self._read_json(target / "entry.json")
        expected_keys = {"schema", "job_id", "item_id", "result_digest", "source_repository",
                         "source_verified_at_acquisition", "source_plan", "acquisition_inventory", "entry_path",
                         "guidance_unavailable_reason", "trust_basis"}
        if (set(receipt) != expected_keys or receipt["schema"] != "ach.review-choice-receipt/1"
                or receipt["job_id"] != job_id or receipt["item_id"] != item_id
                or receipt["result_digest"] != digest(result)
                or receipt["source_repository"] != manifest["source"]["repository"]
                or receipt["trust_basis"] != "user_selected_review_catalog_not_certification"):
            raise ValueError("complete package receipt mismatch; overwrite refused")
        plan = receipt["source_plan"]
        self._bound_source(result, plan)
        if receipt["source_verified_at_acquisition"] != plan["source"]:
            raise ValueError("receipt source differs from bound plan")
        # Even if the catalog did not pin a tree, recompute its identity from the
        # retained immutable commit in the acquired local/shared Git snapshot.
        query = _ACTIVE_REVIEW_CHOICE_QUERY.get()
        if query is not None and query.get("library") is self:
            job_state = query["jobs"].get(job_id)
            if (not job_state or job_state["source"] != manifest["source"]
                    or job_state["selection_digest"] != digest(selection)):
                raise ValueError("review-choice selection changed during query")
            source_key = self._query_source_key(job_id, manifest["source"])
            source_state = query["sources"].get(source_key)
            if source_state is None:
                raise ValueError("review-choice source changed during query")
            if source_state["error"] is not None:
                raise source_state["error"]
            snapshot = source_state["query_view"]
        else:
            from .local_git_source import LocalGitSnapshot
            from .remote_git_source import SharedRemoteSnapshot
            if manifest["source"]["repository"].startswith("file:"):
                snapshot = LocalGitSnapshot(self._safe(self._job(job_id) / "source.git"), manifest["source"]["commit"])
            else:
                manager = SharedRemoteSnapshot(self._safe(self.base / "sources"), manifest["source"], transport=self.source_transport)
                snapshot = self._verified_remote(manager)
        validate_plan(plan)
        original = preview_package(snapshot, item_id, **plan["limits"])
        if {k: v for k, v in original.items() if k != "limits"} != {k: v for k, v in plan.items() if k != "limits"}:
            raise ValueError("receipt does not match fixed-commit asset root")
        # Stored bounded acquisition limits apply to verification only, not new
        # acquisition/export authority. Default readers can inspect larger packages
        # previously obtained with explicit operator capacity configuration.
        plan = original
        directory = self._safe(target / "complete")
        full = verify_package(directory, plan)
        if full != receipt["acquisition_inventory"]:
            raise ValueError("complete package bytes/modes/inventory changed")
        guide, text, reason = self._guidance(result, directory, plan)
        if guide != receipt["entry_path"] or reason != receipt["guidance_unavailable_reason"]:
            # Reinterpret old rejected identifiers only after verifying the complete fixed-source package.
            if (item_id.startswith("experts/") and receipt["entry_path"] is None
                    and receipt["guidance_unavailable_reason"] == "invalid Expert entry identifier"
                    and guide is not None and reason is None):
                receipt = {**receipt, "entry_path": guide, "guidance_unavailable_reason": None}
            else:
                raise ValueError("primary guidance selection changed")
        return result, receipt, directory, ({guide: text} if guide is not None else {})

    def _verify_entry(self, item_id, job_id, manifest, selection):
        result, _, _, guidance = self._verify_complete(item_id, job_id, manifest, selection)
        return result, guidance

    @staticmethod
    def _query_source_key(job_id, source):
        return ("local", job_id) if source["repository"].startswith("file:") else ("remote", digest(source))

    @staticmethod
    def _local_query_identity(snapshot):
        objects = safe_path(snapshot.cache, snapshot.cache / "objects")
        if objects.is_symlink() or not objects.is_dir():
            raise ValueError("local Git object store missing")
        files, total, count = [], 0, 0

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
                if count > 20000:
                    raise ValueError("local Git object count capacity exceeded")
                raw, mode = read_regular(objects, relative, MAX_OBJECT_BYTES - total)
                total += len(raw)
                files.append((relative, len(raw), hashlib.sha256(raw).hexdigest(), mode))
        root_tree = snapshot.root_tree()
        snapshot._git("fsck", "--strict", "--no-reflogs", "--no-dangling", snapshot.commit)
        return root_tree, tuple(files)

    def _query_job_state(self, job_id):
        _, manifest, selection = self._load(job_id)
        return {
            "revision": self.trust_revision(job_id),
            "selection_digest": digest(selection),
            "accepted": selection["accepted"],
            "selected_ids": frozenset(selection["selected_ids"]),
            "source": manifest["source"],
            "manifest": manifest,
            "selection": selection,
        }

    def _active_query_job_state(self, job_id):
        query = _ACTIVE_REVIEW_CHOICE_QUERY.get()
        if query is None or query.get("library") is not self:
            return None
        state = query["jobs"].get(job_id)
        if state is not None and self.trust_revision(job_id) != state["revision"]:
            raise ValueError("review-choice selection changed during query")
        return state

    def _query_state(self, job_id=None):
        # Receipts and trust records use atomic file replacement and no-follow reads.
        entries, entry_jobs, jobs = [], {}, {}
        for plural in ("skills", "experts"):
            parent = self._safe(self.base / "entries" / plural)
            if not parent.exists():
                continue
            for entry in sorted(parent.iterdir()):
                item_id = plural + "/" + entry.name
                try:
                    receipt = self._read_json(entry / "entry.json")
                    receipt_digest = digest(receipt)
                    receipt_job = receipt.get("job_id")
                except (OSError, ValueError, KeyError, TypeError):
                    receipt_digest, receipt_job = None, None
                if job_id is not None and receipt_job != job_id:
                    continue
                entries.append((item_id, receipt_digest, receipt_job))
                if receipt_job is None or receipt_job in jobs:
                    entry_jobs[item_id] = receipt_job
                    continue
                try:
                    jobs[receipt_job] = self._query_job_state(receipt_job)
                except (OSError, ValueError, KeyError, TypeError):
                    jobs[receipt_job] = None
                entry_jobs[item_id] = receipt_job
        if job_id is not None and job_id not in jobs:
            jobs[job_id] = self._query_job_state(job_id)
        return tuple(entries), entry_jobs, jobs

    def _observe_query_source(self, snapshot_path, manager):
        from .local_git_source import observe_path, observe_tree

        if manager is not None:
            snapshot_path = safe_path(manager.sources, manager.cache)
            stopped = safe_path(manager.sources, manager.base / "stopped.json")
            return observe_tree(snapshot_path), observe_path(stopped)
        return observe_tree(self._safe(snapshot_path)), None

    def _begin_query(self, job_id=None):
        from .local_git_source import LocalGitSnapshot, LocalGitSnapshotQueryView
        from .remote_git_source import SharedRemoteSnapshot

        # allow_fetch=False only reads the atomically published cache; resume may call status while holding the admission lock.
        active_state = self._active_state()
        entries, entry_jobs, jobs = self._query_state(job_id)
        if self._active_state() != active_state:
            raise ValueError("active capability versions changed during query snapshot")
        active_sources = {}
        for item_id, source_job in entry_jobs.items():
            state = jobs.get(source_job)
            if (state and state["accepted"] and item_id in state["selected_ids"]):
                key = self._query_source_key(source_job, state["source"])
                active_sources[key] = (source_job, state["source"])
        state = jobs.get(job_id)
        if state and state["accepted"] and not state["source"]["repository"].startswith("file:"):
            key = self._query_source_key(job_id, state["source"])
            if key not in active_sources:
                acquisition = self._read_live_json(self._safe(self._job(job_id) / "acquisition.json"))
                if acquisition.get("status") in {"cached", "fetched"}:
                    active_sources[key] = (job_id, state["source"])

        sources = {}
        for key, (source_job, source) in active_sources.items():
            if source["repository"].startswith("file:"):
                snapshot = LocalGitSnapshot(
                    self._safe(self._job(source_job) / "source.git"), source["commit"]
                )
                observation = None
                try:
                    observation = self._observe_query_source(snapshot.cache, None)
                    identity = self._local_query_identity(snapshot)
                    error = None
                except (OSError, ValueError, KeyError) as caught:
                    identity, error = None, caught
                sources[key] = {"snapshot_path": snapshot.cache, "manager": None,
                                "observation": observation,
                                "query_view": LocalGitSnapshotQueryView(
                                    snapshot, verified_root_tree=identity[0] if identity else None),
                                "error": error}
                continue
            manager = SharedRemoteSnapshot(
                self._safe(self.base / "sources"), source, transport=self.source_transport
            )
            observation = None
            try:
                observation = self._observe_query_source(manager.cache, manager)
                snapshot, receipt = manager.acquire(allow_fetch=False)
                sources[key] = {"manager": manager, "snapshot_path": manager.cache, "observation": observation,
                                "query_view": LocalGitSnapshotQueryView(
                                    snapshot, verified_root_tree=receipt.get("root_tree")),
                                "error": None}
            except (OSError, ValueError, KeyError) as error:
                # Match live reads: an unavailable source makes its own entries
                # unavailable, while other fixed sources can still be searched.
                sources[key] = {"manager": manager, "snapshot_path": manager.cache, "observation": observation,
                                "query_view": None, "error": error}
        return {"library": self, "job_filter": job_id, "entries": entries,
                "entry_jobs": entry_jobs, "jobs": jobs, "sources": sources,
                "active_state": active_state, "active_map": active_state["items"], "verified_packages": {}}

    def _finish_query(self, context):
        # Whole-content verification ran once after the first observation. Check
        # for changes before trust/receipt reconciliation without rereading bytes.
        for source in context["sources"].values():
            try:
                observation = self._observe_query_source(source["snapshot_path"], source["manager"])
            except (OSError, ValueError) as error:
                initial = source["error"]
                if source["observation"] is not None or type(error) is not type(initial) or str(error) != str(initial):
                    raise ValueError("review-choice source changed during query") from error
            else:
                if observation != source["observation"]:
                    raise ValueError("review-choice source changed during query")

        from .local_git_source import observe_tree

        for directory, observed in context["verified_packages"].items():
            if observe_tree(self._safe(directory)) != observed:
                raise ValueError("review-choice package changed during query")

        def reconcile_trust_and_entries():
            entries, _, jobs = self._query_state(context["job_filter"])
            if entries != context["entries"]:
                raise ValueError("review-choice entries changed during query")
            if self._active_state() != context["active_state"]:
                raise ValueError("active capability versions changed during query")
            if any(jobs.get(job) != state for job, state in context["jobs"].items()):
                raise ValueError("review-choice selection changed during query")

        if context["final_state_lock_held"]:
            reconcile_trust_and_entries()
        else:
            with self._locked(shared=True):
                reconcile_trust_and_entries()

    def _query(self, operation, job_id=None, *, final_state_lock_held=False):
        context = self._begin_query(job_id)
        context["final_state_lock_held"] = final_state_lock_held
        token = _ACTIVE_REVIEW_CHOICE_QUERY.set(context)
        try:
            result = operation()
            self._finish_query(context)
            return result
        finally:
            _ACTIVE_REVIEW_CHOICE_QUERY.reset(token)

    def capabilities(self):
        return self._query(super().capabilities)

    def prepare_discovery(self):
        """Warm the server's metadata view only for an already populated library."""
        if (self.base / "entries").is_dir():
            self.discovery_rows()

    @staticmethod
    def _names_digest():
        return digest(_SOURCE_NAMES)

    def discovery_rows(self):
        """A caller requesting all rows needs an immediate check of the whole snapshot."""
        return discovery_cache.snapshot(self, eager=True).rows

    def discover(self, render):
        return discovery_cache.discover(self, render)

    def search(self, query="", *, types=None, domains=None, statuses=None, readiness=None, limit=20,
               _candidates=False, _changed=None):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("search limit must be 1..100")
        if _changed is not None:
            rows = []
            for item in sorted(_changed):
                plural, identifier = item.split("/", 1)
                try:
                    value = self.read(identifier, plural[:-1])
                except _reviewed_library.AdmissionBusy:
                    raise
                except (OSError, ValueError, KeyError, StopIteration):
                    continue
                rows.append(self._candidate(value, query))
            return rows
        return self._query(lambda: super(ReviewChoiceLibrary, self).search(
            query, types=types, domains=domains, statuses=statuses, readiness=readiness, limit=limit, _candidates=_candidates
        ))

    def status(self, job_id):
        return self._query(lambda: self._status(job_id), job_id=job_id)

    def _status_while_locked(self, job_id):
        return self._query(lambda: self._status(job_id), job_id=job_id,
                           final_state_lock_held=True)

    def _complete_status_fields(self, item_id, job_id, manifest, selection):
        from .local_git_source import observe_tree

        directory = self._safe(self._entry(item_id) / "complete")
        observed = observe_tree(directory)
        _, receipt, _, guidance = self._verify_complete(item_id, job_id, manifest, selection)
        _ACTIVE_REVIEW_CHOICE_QUERY.get()["verified_packages"][directory] = observed
        plan = receipt["source_plan"]
        inventory = receipt["acquisition_inventory"]
        tree = receipt["source_verified_at_acquisition"]["tree_oid"]
        return {
            "state": "configured", "content_enabled": bool(guidance), "filesystem_verified": True,
            "package_configured": True, "guide_available": bool(guidance), "guidance_available": bool(guidance),
            "retained_file_count": len(inventory), "retained_bytes": sum(f["bytes"] for f in inventory),
            "source_tree_oid": tree, "content_identity": tree,
            "source_file_count": len(plan["files"]), "source_bytes": plan["total_bytes"],
            **({"guidance_unavailable_reason": receipt["guidance_unavailable_reason"]} if not guidance else {}),
        }

    def _status(self, job_id):
        job_state = self._active_query_job_state(job_id)
        value = super()._status_with_verification(job_id, self._complete_status_fields)
        if job_state is not None:
            manifest, selection = job_state["manifest"], job_state["selection"]
        else:
            _, manifest, selection = self._load(job_id)
        progress_path = self._safe(self._job(job_id) / "progress.json")
        progress = self._read_json(progress_path) if progress_path.exists() else {}
        acquisition = value.get("last_acquisition") or {}
        query = _ACTIVE_REVIEW_CHOICE_QUERY.get()
        source = (query["sources"].get(self._query_source_key(job_id, manifest["source"]))
                  if query is not None and query.get("library") is self else None)
        source_error = source.get("error") if source and acquisition.get("status") in {"cached", "fetched"} else None
        if source_error is not None:
            source_status = getattr(source_error, "status", None)
            if source_status not in ("cache_invalid", "needs_explicit_fetch", "access_denied", "redirect_refused"):
                source_status = "source_integrity_failure"
            acquisition = {**acquisition, "status": source_status}
            source_reason = ("来源快照校验失败，原文件已保留。" if source_status == "cache_invalid"
                             else "来源快照当前无法校验，请检查来源状态。")
        for item in value["items"]:
            item.update(source_commit=manifest["source"]["commit"], source_path=item["id"],
                        complete_package_export_requires_confirmation=True)
            if not item.get("package_configured"):
                saved = progress.get(item["id"], {})
                item.update(package_configured=False, guide_available=False, guidance_available=False,
                            content_identity=saved.get("content_identity"),
                            source_file_count=saved.get("source_file_count"),
                            source_bytes=saved.get("source_bytes"))
            if item.get("state") == "pending_source":
                if source_error is not None:
                    item["reason"] = source_reason
                elif acquisition.get("status") in {"cached", "fetched"}:
                    item.pop("reason", None)
            elif (source_error is not None and item.get("state") == "binding_mismatch"
                  and item.get("reason") == str(source_error)):
                item["reason"] = source_reason
            item["acquisition_outcome"] = self._acquisition_outcome(
                item, progress.get(item["id"], {}), acquisition)
        counts = {outcome: sum(item.get("acquisition_outcome") == outcome for item in value["items"])
                  for outcome in ("success", "pending_retry", "restricted", "failed")}
        run = progress.get("_acquisition", {})
        writer_active = self._writer_active()
        background_active = self._background_active(job_id)
        fallback = "progress_metadata_unavailable" if any(i in progress for i in selection["selected_ids"]) else "not_started"
        phase = run.get("phase", fallback)
        resumable_phases = {"scheduled", "preparing_source", "reading_local_snapshot", "fetching_snapshot",
                            "verifying_snapshot", "acquiring_packages", "planning_package",
                            "materializing_package", "verifying_final"}
        interrupted_phase = phase if phase in resumable_phases and writer_active is False and background_active is False else None
        if interrupted_phase:
            phase = "interrupted"
        elif phase in resumable_phases and writer_active is not True and background_active is not True and (writer_active is None or background_active is None):
            phase = "activity_unknown"
        phase = self._completion_phase(phase, counts)
        failure = self._background_failure(job_id, run)
        if failure is not None and writer_active is False and background_active is False:
            phase, interrupted_phase = "worker_failed", None
            value["background_worker"] = failure
        if not selection["accepted"]:
            phase, interrupted_phase = "selection_inactive", None
        value.update(package_configured=sum(i["package_configured"] for i in value["items"]),
                     guide_available=sum(i["guide_available"] for i in value["items"]),
                     admitted=sum(i["guide_available"] for i in value["items"]),
                     exceptions_or_pending=sum(not i["package_configured"] for i in value["items"]),
                     acquisition_counts=counts,
                     mode="review_choice", package_limits={"max_files": 10000, "max_package_bytes": 512 * 1024 * 1024, "max_file_bytes": 128 * 1024 * 1024, **self.package_limits},
                     withdrawal_note="Stops ACH reads/exports for this source job and its derived V2 versions; retains managed bytes. Already exported external files cannot be recalled.")
        value["acquisition_preflight"] = self._preflight(job_id, manifest, selection)
        value["acquisition_progress"] = {
            "phase": phase, "interrupted_phase": interrupted_phase,
            "writer_active": writer_active, "background_active": background_active, "current_item": run.get("current_item"),
            "attempt_id": run.get("attempt_id"), "writer_attempt": run.get("writer_attempt"),
            "packages_total": len(selection["selected_ids"]),
            "packages_verified": value["package_configured"],
            "acquisition_counts": counts,
            "current_package_bytes_verified": run.get("current_package_bytes_verified"),
            "current_package_bytes_total": run.get("current_package_bytes_total"),
            "current_package_files_verified": run.get("current_package_files_verified"),
            "current_package_files_total": run.get("current_package_files_total"),
            "source_status": acquisition["status"] if source_error is not None else run.get("source_status"), "last_item": run.get("last_item"),
            "last_error": run.get("last_error"),
        }
        return value

    @staticmethod
    def _acquisition_outcome(item, saved, acquisition):
        if item["package_configured"]:
            return "success"
        state = item.get("state")
        reason = (item.get("reason") or saved.get("reason") or "").lower()
        if state == "trust_not_active":
            return "pending_retry"
        if state == "binding_mismatch":
            return "failed"
        if state == "pending_source":
            status = acquisition.get("status")
            if status in {"access_denied", "redirect_refused", "capacity_exceeded", "disk_insufficient", "missing_dependency"}:
                return "restricted"
            if status in {"cached", "fetched", "network_unavailable", "needs_source", "source_not_cached", "needs_explicit_fetch"}:
                return "pending_retry"
            return "failed"
        if state == "materializing_package":
            return "pending_retry"
        if state == "pending_content":
            if any(term in reason for term in ("capacity", "source links and submodules unsupported",
                                               "lfs pointer unsupported", "symlink")):
                return "restricted"
            if "no such file" in reason or "temporar" in reason or "resource busy" in reason:
                return "pending_retry"
            return "failed"
        if state in {"needs_content", "verified"}:
            return "pending_retry"
        return "failed"

    def read(self, capability_id, capability_type, *, require_guidance=True, manifest_digest=None):
        if capability_type not in {"skill", "expert"}:
            raise ValueError("only Skill and Expert supported")
        item_id = ("skills/" if capability_type == "skill" else "experts/") + _component(capability_id)
        query = _ACTIVE_REVIEW_CHOICE_QUERY.get()
        if manifest_digest is None:
            if query is not None and query.get("library") is self:
                manifest_digest = query["active_map"].get(item_id)
                if manifest_digest is None:
                    legacy = self._read_json(self._entry(item_id) / "entry.json")
                    manifest_digest = legacy.get("job_id")
            else:
                manifest_digest = self._current_version(item_id)
        if not isinstance(manifest_digest, str):
            raise ValueError("capability has no active verified version")
        version_entry = self._version_entry(manifest_digest, item_id)
        if (version_entry / "entry.json").exists():
            with self._locked(shared=True):
                candidate, receipt, _, guidance = self._verify_version(manifest_digest, item_id)
                if require_guidance and not guidance:
                    raise ValueError("guidance_unavailable: complete package has no primary guidance")
                result = candidate["result"]
                body = "\n\n".join(guidance[p] for p in sorted(guidance))
                catalog = self._package_catalog(body, result, receipt)
                catalog["catalog_source_metadata"]["version_review_status"] = "unreviewed"
                catalog["catalog_source_metadata"]["old_review_inherited"] = False
                return {"id": capability_id, "type": capability_type, "body": body,
                        "files": guidance, "content_enabled": True, "package_configured": True,
                        "guide_available": bool(guidance), "guidance_available": bool(guidance),
                        "filesystem_verified": True, "dependency_readiness": "unverified",
                        "execution_authorized": False, "source": "maintainer-release",
                        "release_id": manifest_digest, "version": catalog["version"],
                        "manifest_digest": manifest_digest, "result_digest": receipt["result_digest"],
                        "historical_assessment": {}, "version_review_status": "unreviewed",
                        "old_review_inherited": False, **catalog,
                        "source_repository": receipt["source_repository"],
                        "source_commit": receipt["source_verified_at_acquisition"]["commit"],
                        "scope_note": "Freshly confirmed fixed-source guidance; version review remains unknown. No execution or permissions granted.",
                        "retained_file_count": len(receipt["acquisition_inventory"]),
                        "readable_file_count": len(guidance),
                        "source_tree_oid": receipt["source_verified_at_acquisition"]["tree_oid"],
                        "trust_basis": receipt["trust_basis"]}
        return self._read_release_version(capability_id, capability_type, item_id,
                                          manifest_digest, require_guidance=require_guidance)

    def _read_release_version(self, capability_id, capability_type, item_id, job_id, *, require_guidance):
        with self._locked(shared=True):
            entry = self._safe(self._entry(item_id) / "entry.json")
            if not entry.exists():
                raise ValueError("capability version is not installed")
            receipt = self._read_json(entry)
            if receipt.get("job_id") != job_id:
                raise ValueError("capability read binding belongs to another version or typed ID")
            query = _ACTIVE_REVIEW_CHOICE_QUERY.get()
            job_state = self._active_query_job_state(job_id)
            if job_state is not None:
                entry_state = next(((saved_digest, saved_job) for saved_id, saved_digest, saved_job
                                    in query["entries"] if saved_id == item_id), None)
                if entry_state != (digest(receipt), job_id):
                    raise ValueError("review-choice entries changed during query")
                manifest, selection = job_state["manifest"], job_state["selection"]
            else:
                _, manifest, selection = self._load(job_id)
            result, receipt, _, guidance = self._verify_complete(item_id, job_id, manifest, selection)
            if require_guidance and not guidance:
                raise ValueError("guidance_unavailable: complete package is configured; explicit export remains available")
            catalog = self._package_catalog(next(iter(guidance.values()), ""), result, receipt)
            return {"id": capability_id, "type": capability_type, "body": "\n\n".join(guidance.values()),
                    "files": guidance, "content_enabled": True, "package_configured": True,
                    "guide_available": bool(guidance), "guidance_available": bool(guidance), "filesystem_verified": True,
                    "dependency_readiness": "unverified", "execution_authorized": False,
                    "source": "maintainer-release", "release_id": manifest["release_id"],
                    "manifest_digest": receipt["job_id"], "result_digest": digest(result),
                    "historical_assessment": {}, "review": copy.deepcopy(result["review"]), **catalog,
                    "scope_note": "Complete fixed-source files retained; MCP returns primary guidance only. Export requires a new explicit host choice; no execution/registration.",
                    "retained_file_count": len(receipt["acquisition_inventory"]), "readable_file_count": len(guidance),
                    "source_tree_oid": receipt["source_verified_at_acquisition"]["tree_oid"],
                    "trust_basis": "user_selected_review_catalog_not_certification"}

    @staticmethod
    def _capability(value):
        capability = MaintainerLibrary._capability(value)
        purpose_name = value.get("purpose_name")
        tags = list(dict.fromkeys(value.get("triggers", [])))
        return replace(capability, name=purpose_name if isinstance(purpose_name, str) else capability.name,
                       description=value.get("description", ""), tags=tags,
                       entry_keywords=entry_keywords(value["body"]),
                       domains=list(value.get("domains", [])), functions=list(value.get("functions", [])),
                       dependencies=list(value.get("dependencies", [])),
                       compatibility={**capability.compatibility, **value.get("compatibility", {})},
                       version=value.get("version", "unknown"),
                       trust_level=("user_selected_unreviewed" if value.get("version_review_status") == "unreviewed"
                                    else capability.trust_level),
                       asset_path=(".review-choice-library/versions/" + value["manifest_digest"] + "/entries/"
                                   if value.get("version_review_status") == "unreviewed"
                                   else ".review-choice-library/entries/")
                                  + ("skills/" if value["type"] == "skill" else "experts/") + value["id"],
                       source_metadata={**capability.source_metadata,
                                        "admission_kind": ("review_choice_version_v1"
                                                           if value.get("version_review_status") == "unreviewed"
                                                           else "review_choice_v1"),
                                        **({"review": copy.deepcopy(value["review"])} if "review" in value else {}),
                                        **copy.deepcopy(value.get("catalog_source_metadata", {}))})

    @staticmethod
    def _package_catalog(body, result, receipt):
        values = package_metadata(body)
        source = receipt["source_verified_at_acquisition"]
        profession = values.get("profession")
        if not isinstance(profession, dict) or any(
                key not in {"en", "zh"} or not isinstance(value, str) or not value.strip()
                for key, value in profession.items()):
            profession = {}
        purpose_fields = [key for key in ("description", "description_zh", "description_en", "summary", "purpose_name")
                          if isinstance(values.get(key), str) and values[key].strip()]
        purpose_fields.extend(f"profession.{key}" for key in ("en", "zh") if key in profession)
        display_names = []
        name_fields = []
        for field in ("displayName", "display_name", "display_name_zh", "display_name_en"):
            raw = values.get(field)
            localized = raw if isinstance(raw, dict) else {"": raw}
            for locale, name in localized.items():
                if isinstance(name, str) and name and len(name) <= 128 and name not in display_names:
                    display_names.append(name)
                    name_fields.append(f"{field}.{locale}" if locale else field)
        descriptions = []
        for key in ("description", "description_zh", "description_en"):
            value = values.get(key)
            if isinstance(value, str) and value.strip() and value not in descriptions:
                descriptions.append(value.strip())
        purpose_description = " ".join(descriptions)
        role_context = [profession[key] for key in ("en", "zh") if key in profession]
        declared = bool(purpose_fields or values.get("triggers"))
        declared_version = values.get("version", "unknown")
        entry_path = receipt.get("entry_path")
        source_file = next((item for item in receipt.get("source_plan", {}).get("files", [])
                            if item.get("path") == entry_path), None)
        purpose_evidence = {"source_path": entry_path, "source_commit": source["commit"],
                            "source_blob_oid": source_file.get("blob_oid") if source_file else None,
                            "fields": purpose_fields}
        supplemental = _SOURCE_NAMES.get(purpose_evidence["source_blob_oid"], {})
        return {
            "description": purpose_description,
            "purpose_name": values.get("purpose_name") or profession.get("zh") or profession.get("en") or result["id"],
            "purpose_role_context": role_context,
            "triggers": values.get("triggers", []),
            **{k: values[k] for k in ("domains", "functions") if k in values},
            "dependencies": values.get("dependencies", []),
            "compatibility": {"hosts": values["compatibility"]} if values.get("compatibility") else {},
            "version": declared_version if declared_version != "unknown" else source["commit"],
            "declared_version": declared_version,
            "catalog_source_metadata": {**{key: values[key] for key in ("aliases", "summary", "tags", "name") if key in values},
                                        "purpose_status": "declared" if declared else "unknown",
                                        "purpose_source": "package_frontmatter" if declared else "unknown",
                                        "triggers_status": "declared" if "triggers" in values else "unknown",
                                        "dependencies_status": "declared" if "dependencies" in values else "unknown",
                                        "compatibility_status": "declared" if "compatibility" in values else "unknown",
                                        "source_commit": source["commit"],
                                        "source_repository": receipt["source_repository"],
                                        "source_tree_oid": source["tree_oid"],
                                        "declared_version": declared_version,
                                        "purpose_role_context": role_context,
                                        "display_names": display_names,
                                        "display_name_fields": name_fields,
                                        "supplemental_names": supplemental.get("names", []),
                                        "name_reference": supplemental.get("reference"),
                                        "purpose_descriptions": descriptions,
                                        "purpose_evidence": purpose_evidence,
                                        "review_version": result["source"]["commit"] if "review" in result else None},
        }

    @staticmethod
    def _matches_query(value, card, query):
        metadata = card["source_metadata"]
        description = searchable_description(card["description"])
        terms = " ".join([value["id"], card["name"], description, *card["tags"], *card["dependencies"],
                          *metadata.get("display_names", []), *metadata.get("supplemental_names", []),
                          *metadata.get("purpose_role_context", [])])
        terms = unicodedata.normalize("NFKC", terms).casefold()
        query = unicodedata.normalize("NFKC", query).strip().casefold()
        if query in terms or matches_purpose_query(query, metadata, description):
            return True
        if re.fullmatch(r"[\u3400-\u9fff]{2,12}", query) and len(query) % 2 == 0:
            aliases = {"会议": ("会议", "meeting"), "纪要": ("纪要", "minutes", "notes", "行动项"),
                       "股票": ("股票", "个股", "a股", "stock", "equity"),
                       "分析": ("分析", "analysis", "analy"),
                       "整理": ("整理", "提取", "归纳", "summarize", "organize", "extract")}
            return all(any(word in terms for word in aliases.get(part, (part,)))
                       for part in (query[i:i + 2] for i in range(0, len(query), 2)))
        return all(word in terms for word in query.split()) if len(query.split()) > 1 else False

    def withdraw(self, job_id, **kwargs):
        result = super().withdraw(job_id, **kwargs)
        return {**result, "external_exports_recalled": False,
                "note": "Subsequent ACH reads/exports stop for this source job and its derived V2 versions; managed bytes/history remain. Files already copied elsewhere cannot be recalled."}

    def _destination(self, destination, manifest):
        if not isinstance(destination, (str, Path)) or not str(destination):
            raise ValueError("explicit export destination required")
        path = Path(destination)
        if not path.is_absolute() or path.resolve() != path:
            raise ValueError("canonical absolute export destination required")
        safe_path(Path(path.anchor), path)
        if path.exists() and not path.is_dir():
            raise ValueError("export destination must be a directory")
        forbidden = [self.root]
        if manifest["source"]["repository"].startswith("file:"):
            forbidden.append(Path(unquote(urlparse(manifest["source"]["repository"]).path)))
        if any(path == r or path in r.parents or r in path.parents for r in forbidden):
            raise ValueError("export destination must be separate from managed data and source")
        return path

    def export(self, job_id, *, selected_ids, destination, expected_trust_revision=_UNSET):
        """Copy selected complete packages to destination/{skills,experts}/slug.

        Confirmation is fresh and bound to source, review, IDs, destination and
        choice revision. It is NOT permission to run, register or install them.
        """
        _, manifest, selection = self._load(job_id)
        if (not isinstance(selected_ids, list) or not selected_ids or any(not isinstance(i, str) for i in selected_ids)
                or len(set(selected_ids)) != len(selected_ids)
                or not set(selected_ids) <= set(selection["selected_ids"]) or not selection["accepted"]):
            raise ValueError("active selected item subset required")
        ids = sorted(selected_ids)
        for item_id in ids:
            self._entry(item_id)
        target_root = self._destination(destination, manifest)
        revision = self.trust_revision(job_id)
        self._check_revision(job_id, expected_trust_revision)
        request = {"operation": "export_review_choice", "job_id": job_id, "manifest_digest": job_id,
                   "release_id": manifest["release_id"], "source": manifest["source"],
                   "selected_ids": ids, "destination": str(target_root), "trust_revision": revision,
                   "scope": "complete regular files including binary attachments, preserving executable mode; no source execution/host registration",
                   "meaning": "new explicit permission to copy these complete packages to this exact destination; prior guidance selection is not export permission",
                   "withdrawal_note": "ACH can stop future reads/exports for this source job and its derived V2 versions; it cannot recall external copies"}
        decision = self._decision(request)
        if not decision.accepted:
            return {"job_id": job_id, "exported": False, "host_event_id": decision.event_id, "items": [], "execution_authorized": False}
        with self._locked():
            self._check_revision(job_id, revision)
            job, manifest, selection = self._load(job_id)
            self._destination(target_root, manifest)
            # Verify every selected managed snapshot before writing any target.
            packets = {i: self._verify_complete(i, job_id, manifest, selection) for i in ids}
            # A fresh export respects this operator instance's configured capacity;
            # retained/read verification does not silently grant larger-copy budgets.
            for _, acquired, _, _ in packets.values():
                bounded = copy.deepcopy(acquired["source_plan"])
                bounded["limits"] = {"max_files": 10000, "max_package_bytes": 512 * 1024 * 1024,
                                     "max_file_bytes": 128 * 1024 * 1024, **self.package_limits}
                validate_plan(bounded)
            export_id = digest(request)
            receipt_path = self._safe(job / "exports" / (export_id + ".json"))
            previous = self._read_json(receipt_path) if receipt_path.exists() else None
            if previous and previous.get("request") != request:
                raise ValueError("export receipt binding changed")
            receipt = {"request": request, "host_event_id": decision.event_id, "confirmation_source": decision.source,
                       "items": copy.deepcopy(previous.get("items", {})) if previous else {},
                       "execution_authorized": False, "external_exports_recalled": False}
            _json(receipt_path, receipt)
            for item_id in ids:
                _, acquired, source_directory, _ = packets[item_id]
                plan = acquired["source_plan"]
                inventory = acquired["acquisition_inventory"]
                target = safe_path(target_root, target_root / item_id)
                try:
                    safe_path(Path(target_root.anchor), target_root)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    safe_path(target_root, target)
                    old = receipt["items"].get(item_id, {})
                    if target.exists():
                        try:
                            exact = verify_package(target, plan) == inventory
                        except (OSError, ValueError, KeyError):
                            exact = False
                        if not exact:
                            stat = target.stat()
                            if old.get("state") != "copying" or old.get("directory_identity") != [stat.st_dev, stat.st_ino]:
                                raise ValueError("existing different/incomplete package without matching export receipt; overwrite refused")
                    else:
                        target.mkdir()  # exclusive: never replace an existing package directory
                    stat = target.stat()
                    identity = [stat.st_dev, stat.st_ino]
                    receipt["items"][item_id] = {"state": "copying", "directory_identity": identity,
                                                 "source": acquired["source_verified_at_acquisition"],
                                                 "inventory_digest": digest(inventory), "file_count": len(inventory),
                                                 "total_bytes": sum(f["bytes"] for f in inventory)}
                    _json(receipt_path, receipt)
                    safe_path(Path(target_root.anchor), target)
                    now = target.stat()
                    if [now.st_dev, now.st_ino] != identity:
                        raise ValueError("export directory replaced during copy")
                    actual = copy_verified_package(source_directory, plan, target, resume=True)
                    now = target.stat()
                    if [now.st_dev, now.st_ino] != identity or actual != inventory:
                        raise ValueError("export bytes/tree/directory verification failed")
                    receipt["items"][item_id].update(state="exported", destination=str(target), filesystem_verified=True)
                except (OSError, ValueError, KeyError) as error:
                    # Retain copying identity to allow a matching partial retry;
                    # never label a partial write as an exported complete asset.
                    receipt["items"].setdefault(item_id, {})["error"] = str(error)
                _json(receipt_path, receipt)
            rows = [{"id": i, **receipt["items"][i]} for i in ids]
            return {"job_id": job_id, "export_id": export_id, "exported": all(r.get("state") == "exported" and "error" not in r for r in rows),
                    "destination": str(target_root), "items": rows, "host_event_id": decision.event_id,
                    "execution_authorized": False, "host_registration_performed": False,
                    "external_exports_recalled": False}
