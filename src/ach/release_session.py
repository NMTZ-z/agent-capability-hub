"""Normal MCP release discovery and session-bound host-submitted choices.

Uses no client identity claims as authentication and never falls back to accepting
caller/package booleans. Local release paths are selected by the operator at serve.
"""
from __future__ import annotations

import asyncio
import copy
import json
import inspect
import re
import shlex
from pathlib import Path
import sys
import threading
import time
import uuid

from .maintainer_declarations import is_declaration
from .purpose_catalog import build_review_choice_catalog
from .review_catalog import builtin_review_release, is_review_choice, summary as review_summary
from .review_choice_library import ReviewChoiceLibrary
from .local_git_source import read_regular
from .maintainer_library import HostDecision, MaintainerLibrary, _UNSET
from .reviewed_library import ReviewedLibrary, _json
from .maintainer_results import digest, select_release, validate_release
from .remote_git_source import acquisition_plan


class ReleaseSession:
    def __init__(self, root, release_paths=(), *, confirmation_timeout=45.0, package_limits=None,
                 run_sync=asyncio.to_thread):
        self.library = MaintainerLibrary(root)
        self.package_limits = dict(package_limits or {})
        self.review_library = ReviewChoiceLibrary(root, package_limits=self.package_limits)
        self.paths = tuple(Path(p) for p in release_paths)
        self.builtin = builtin_review_release() if not self.paths else None
        self.previews = {}
        self._previews_lock = threading.Lock()
        self.confirmation_timeout = confirmation_timeout
        self._run_sync = run_sync
        self._catalog()  # Fail startup on invalid configured release documents.

    def library_for(self, manifest):
        return self.review_library if is_review_choice(manifest) else self.library

    def job_library(self, job_id):
        # Schema-separated roots; job digest binds the complete manifest.
        if (self.review_library._job(job_id) / "manifest.json").exists():
            return self.review_library
        return self.library

    def _catalog(self):
        catalog = {digest(self.builtin): self.builtin} if self.builtin else {}
        for path in self.paths:
            if not path.is_absolute() or path.resolve() != path:
                raise ValueError("release file must be an explicit canonical absolute regular path")
            raw, _ = read_regular(path.parent, path.name)
            manifest = json.loads(raw)
            validate_release(manifest)
            key = digest(manifest)
            if key in catalog:
                raise ValueError("duplicate configured release")
            catalog[key] = manifest
        return catalog

    def _manifest(self, release_digest):
        manifest = self._catalog().get(release_digest)
        if manifest is None:
            raise ValueError("release missing or changed; rediscover and preview its current digest")
        return manifest

    @staticmethod
    def _summary(manifest):
        return {"release_id": manifest["release_id"], "manifest_digest": digest(manifest),
                "publisher": manifest["publisher"], "statement": manifest["statement"],
                "method": manifest["method"], "standard": manifest["standard"], "source": manifest["source"],
                "result_count": len(manifest["results"]), "exception_count": len(manifest["exceptions"]),
                "total": len(manifest["results"]) + len(manifest["exceptions"]),
                "not_certification": True, "input_schema": manifest["schema"],
                "review_trust_basis": ("user_choice_after_static_review" if is_review_choice(manifest) else "maintainer_self_review_declaration_no_old_evidence_validation" if is_declaration(manifest) else "strict_historical_evidence_binding"),
                **({"review_summary": review_summary(manifest)} if is_review_choice(manifest) else {}), "recommended_ten_is_total_capacity": False,
                "source_acquisition": acquisition_plan(manifest["source"])}

    def _first_run_choice(self):
        path = self.library._safe(self.library.root / '.ach-first-run.json')
        record = None
        if path.exists():
            record = self.library._read_json(path)
            if (not isinstance(record, dict) or set(record) != {
                    'schema', 'choice', 'release_digest', 'source', 'host_event_id', 'confirmation_source', 'trust_revision'}
                    or record['schema'] != 'ach.first-run/1' or record['choice'] not in {'all', 'skip'}
                    or not isinstance(record['release_digest'], str) or re.fullmatch('[a-f0-9]{64}', record['release_digest']) is None
                    or not isinstance(record['source'], dict) or set(record['source']) != {'repository', 'commit'}
                    or not isinstance(record['source']['repository'], str) or not record['source']['repository']
                    or (record['trust_revision'] is not None and (not isinstance(record['trust_revision'], str)
                        or re.fullmatch('[a-f0-9]{64}', record['trust_revision']) is None))
                    or not isinstance(record['source']['commit'], str)
                    or re.fullmatch('[a-f0-9]{40}', record['source']['commit']) is None
                    or not all(isinstance(record[k], str) and record[k] for k in ('host_event_id', 'confirmation_source'))):
                raise ValueError('invalid saved first-run choice; preserve it for operator inspection')
        # A process may stop after the existing trust commit, before the small
        # first-run receipt is written. That exact full selection remains valid.
        if self.builtin is not None:
            key = digest(self.builtin)
            revision = self.review_library.trust_revision(key)
            recover = record is None or (record['choice'] == 'skip' and record['release_digest'] == key
                                         and revision != record['trust_revision'])
            if recover and revision is not None:
                _, manifest, selection = self.review_library._load(key)
                if manifest == self.builtin and selection['accepted'] and set(selection['selected_ids']) == {
                        r['id'] for r in manifest['results']}:
                    return {'schema': 'ach.first-run/1', 'choice': 'all', 'release_digest': key,
                            'source': manifest['source'], 'host_event_id': 'recovered-existing-choice',
                            'confirmation_source': 'existing_verified_selection', 'trust_revision': revision}
        return record

    def preview_first_run(self, session, choice=None, revisit=False):
        if self.builtin is None or choice not in (None, 'all', 'skip') or type(revisit) is not bool:
            raise ValueError('built-in first-run choice must be all or skip')
        previous = self._first_run_choice()
        if previous and not (revisit and previous['choice'] == 'skip' and choice == 'all'):
            return {'status': 'already_decided', 'changed': False, 'first_run': self.first_run_status()}
        value = self.preview(session, digest(self.builtin), first_run={
            'first_run_choice': choice, 'first_run_previous': previous, 'first_run_revisit': revisit,
        })
        if not value['host']['form_elicitation_declared']:
            value['host']['next_step'] = self._operator_first_run_remedy(revisit=revisit)
        return {k: v for k, v in value.items() if k not in {'selected_ids', 'exceptions'}} | {'choice': choice}

    def _operator_first_run_remedy(self, *, revisit=False):
        prefix = [sys.executable, '-m', 'ach', '--root', str(self.library.root), 'first-run-choice']
        all_command = shlex.join(prefix + ['--choice', 'all', '--confirm', '--fetch-remote'] + (['--revisit'] if revisit else []))
        skip_command = shlex.join(prefix + ['--choice', 'skip', '--confirm'])
        return ('当前连接无法提供用户确认。请先查看首次接入说明，再由 ACH 所在电脑的操作员本人，'
                '在 Agent 控制范围之外的终端执行以下二选一；Agent 不得代执行。\n'
                f'全部启用：{all_command}\n跳过：{skip_command}')

    def operator_first_run(self, choice, *, confirm=False, revisit=False):
        if self.builtin is None or choice not in {'all', 'skip'} or type(confirm) is not bool or type(revisit) is not bool:
            raise ValueError('explicit operator choice must be all or skip')
        if not confirm:
            return {'status': 'confirmation_required', 'changed': False,
                    'first_run': self.first_run_status()}
        with ReviewedLibrary(self.library.root)._locked('onboarding.lock'):
            previous = self._first_run_choice()
            if previous and not (revisit and previous['choice'] == 'skip' and choice == 'all'):
                return {'status': 'already_decided', 'changed': False, 'first_run': self.first_run_status()}
            return self._commit_first_run(choice, HostDecision(True, 'operator-' + uuid.uuid4().hex, 'operator_cli'))

    def _commit_first_run(self, choice, decision, expected_trust_revision=_UNSET):
        key = digest(self.builtin)
        if choice == 'all':
            library = ReviewChoiceLibrary(self.library.root, consent_handler=lambda request: decision,
                                          package_limits=self.package_limits)
            library.choose(self.builtin, expected_digest=key,
                           selected_ids=[r['id'] for r in self.builtin['results']],
                           expected_trust_revision=expected_trust_revision)
        record = {'schema': 'ach.first-run/1', 'choice': choice, 'release_digest': key,
                  'source': self.builtin['source'], 'host_event_id': decision.event_id,
                  'confirmation_source': decision.source, 'trust_revision': self.review_library.trust_revision(key)}
        _json(self.library._safe(self.library.root / '.ach-first-run.json'), record)
        return {'status': 'choice_recorded', 'changed': True, 'first_run': self.first_run_status(),
                'execution_authorized': False, 'human_identity_verified': False,
                'choice_provenance': decision.source}

    def first_run_status(self):
        if self.builtin is None:
            return {'decision': 'custom_releases', 'introduction_required': False,
                    'next_tool': 'list_maintainer_releases'}
        previous = self._first_run_choice()
        if previous:
            return {'decision': previous['choice'], 'introduction_required': False,
                    'release_digest': previous['release_digest'],
                    'job_id': previous['release_digest'] if previous['choice'] == 'all' else None,
                    'next_tool': 'get_maintainer_acquisition_progress' if previous['choice'] == 'all' else 'resolve_task',
                    'execution_authorized': False}
        summary = review_summary(self.builtin)
        summary['types'] = {kind: sum(r['type'] == kind for r in self.builtin['results'])
                            for kind in ('expert', 'skill')}
        return {'decision': 'undecided', 'introduction_required': True,
                'choices': ['all', 'skip'], 'summary': summary,
                'release_digest': digest(self.builtin),
                'details_tool': 'get_maintainer_release_items',
                'choice_tool': 'preview_first_run',
                'downloads_started': False, 'execution_authorized': False}

    def list_releases(self):
        return {"releases": [self._summary(m) for _, m in sorted(self._catalog().items())],
                "empty_next_step": "No configured release is available; inspect get_first_run_status. No source download or trust is implicit",
                "remote_acquisition_available": True, "real_remote_acceptance": "see_instance_receipt"}

    def items(self, release_digest, offset=0, limit=50):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("offset must be nonnegative and limit must be 1..100")
        manifest = self._manifest(release_digest)
        if is_review_choice(manifest):
            rows = [dict(item, id=item["asset_id"], scope="complete_package",
                         user_selectable=True, execution_authorized=False)
                    for item in manifest["catalog"]["items"]]
        elif is_declaration(manifest):
            rows = [{"id": r["id"], "type": r["type"], "category": r["category"],
                     "declaration": copy.deepcopy(r["declaration"]), "scope_note": r["declaration"]["note"],
                     "historical_file_review_claimed": False, "dependency_readiness": "unverified",
                     "execution_authorized": False} for r in manifest["results"]] + copy.deepcopy(manifest["exceptions"])
        else:
            rows = [{"id": r["id"], "type": r["type"], "category": r["category"],
                     "scope_note": r["binding"]["scope_note"],
                     "complete_file_count": len(r["binding"]["complete_files"]),
                     "readable_files": r["binding"]["readable_files"],
                     "historical_assessment": r["historical"]["assessment"],
                     "dependency_readiness": "unverified", "execution_authorized": False}
                    for r in manifest["results"]] + copy.deepcopy(manifest["exceptions"])
        rows.sort(key=lambda r: r["id"])
        return {"manifest_digest": release_digest, "total": len(rows), "items": rows[offset:offset+limit],
                "next_offset": offset+limit if offset+limit < len(rows) else None,
                "loads_source_packages": False, "metadata_is_publisher_statement": True}

    def functional_catalog(self, release_digest, offset=0, limit=50):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("offset must be nonnegative and limit must be 1..100")
        manifest = self._manifest(release_digest)
        if not is_review_choice(manifest):
            raise ValueError("functional catalog requires a review-choice release")
        targets = sorted(manifest["results"], key=lambda r: r["id"])[offset:offset+limit]
        acquired, unavailable = [], {}
        for target in targets:
            if not (self.review_library._entry(target["id"]) / "entry.json").exists():
                continue
            try:
                value = self.review_library.read(target["id"].split("/", 1)[1], target["type"],
                                                 manifest_digest=release_digest)
                if value["manifest_digest"] != release_digest:
                    raise ValueError("active package belongs to another release")
                acquired.append(value)
            except (OSError, ValueError, KeyError, StopIteration) as error:
                unavailable[target["id"]] = str(error)
        rows = sorted(build_review_choice_catalog(manifest["catalog"], acquired=acquired),
                      key=lambda r: ("skills/" if r["type"] == "skill" else "experts/") + r["id"])
        page = rows[offset:offset+limit]
        for card in page:
            asset_id = ("skills/" if card["type"] == "skill" else "experts/") + card["id"]
            if asset_id in unavailable:
                card.update(catalog_status="unavailable", metadata_unavailable_reason=unavailable[asset_id])
        return {"manifest_digest": release_digest, "total": len(rows), "items": page,
                "next_offset": offset+limit if offset+limit < len(rows) else None,
                "downloads_started": False, "returns_bodies": False, "execution_authorized": False}

    @staticmethod
    def session_identity(session):
        # SDK 2 creates a request-scoped ServerSession around the server-owned
        # Connection; SDK 1 keeps a stable session. This narrow compatibility
        # seam never uses caller headers, agent labels or supplied session IDs.
        # Unknown SDK wrappers fail closed by not matching a previous preview.
        connection = getattr(session, "_connection", None)
        if connection is None or isinstance(connection, (str, bytes, int, bool)):
            return session
        return connection

    @staticmethod
    def host_capability(session):
        capabilities = getattr(session, "client_capabilities", None)
        if capabilities is None:
            capabilities = getattr(getattr(session, "client_params", None), "capabilities", None)
        if hasattr(capabilities, "model_dump"):
            capabilities = capabilities.model_dump(by_alias=True, exclude_none=True)
        elicitation = capabilities.get("elicitation") if isinstance(capabilities, dict) else None
        supported = isinstance(elicitation, dict) and (not elicitation or isinstance(elicitation.get("form"), dict))
        return {"form_elicitation_declared": supported, "human_identity_verified": False,
                "choice_provenance": "host_submitted_via_session_elicitation",
                "host_policy_requirement": "host must present the bound choice to the user; protocol alone cannot prove a human answered",
                "next_step": None if supported else "This connection has not declared form elicitation. Use the host's supported confirmation integration and reconnect; do not infer consent or change permissions."}

    def _store_preview(self, value):
        token = uuid.uuid4().hex
        now = time.monotonic()
        with self._previews_lock:
            self.previews = {key: old for key, old in self.previews.items() if now - old["created"] < 600}
            if len(self.previews) >= 128:
                raise ValueError("too many outstanding previews; finish or wait for expiry")
            self.previews[token] = {**value, "created": now}
        return token

    def _take_preview(self, session, preview_id, error):
        with self._previews_lock:
            value = self.previews.get(preview_id)
            if value is None or value["session"] is not self.session_identity(session):
                raise ValueError(error)
            return self.previews.pop(preview_id)

    def preview(self, session, release_digest, scope="all", selected_ids=None, operation="choose",
                destination=None, *, first_run=None):
        if session is None:
            raise ValueError("MCP request session required")
        if operation not in {"choose", "withdraw", "export"}:
            raise ValueError("operation must be choose, withdraw or export")
        if operation != "export" and destination is not None:
            raise ValueError("destination is only valid for explicit export")
        if operation == "withdraw":
            _, manifest, selection = self.job_library(release_digest)._load(release_digest)
            if scope != "all" or selected_ids is not None:
                raise ValueError("withdrawal uses the existing exact selection")
            ids = selection["selected_ids"]
        elif operation == "export":
            _, manifest, active = self.job_library(release_digest)._load(release_digest)
            if not is_review_choice(manifest) or not active["accepted"]:
                raise ValueError("export requires an active review-choice selection")
            if scope != "selected" or not isinstance(selected_ids, list) or not set(selected_ids) <= set(active["selected_ids"]):
                raise ValueError("export requires explicit selected subset IDs")
            if not isinstance(destination, str):
                raise ValueError("explicit canonical export destination required")
            target = Path(destination)
            if not target.is_absolute() or target.resolve() != target:
                raise ValueError("export destination must be canonical absolute path")
            ids = selected_ids
        else:
            manifest = self._manifest(release_digest)
            if scope not in {"all", "skills", "experts", "selected"}:
                raise ValueError("scope must be all, skills, experts or selected")
            if scope != "selected" and selected_ids is not None:
                raise ValueError("selected_ids requires selected scope")
            ids = selected_ids if scope == "selected" else [r["id"] for r in manifest["results"]+manifest["exceptions"]
                  if scope == "all" or r["id"].startswith(scope + "/")]
        selection = select_release(manifest, expected_digest=release_digest, selected_ids=ids, accepted=False)
        export_packages = None
        if operation == "export":
            state = self.library_for(manifest).status(release_digest)
            export_packages = [{k: item.get(k) for k in ("id", "package_configured", "retained_file_count", "retained_bytes", "source_tree_oid")}
                               for item in state["items"] if item["id"] in ids]
            if not all(item["package_configured"] for item in export_packages):
                raise ValueError("export requires verified complete packages; resume acquisition first")
        token = self._store_preview({
            "session": self.session_identity(session), "manifest": copy.deepcopy(manifest),
            "selection": selection, "operation": operation,
            "destination": destination, "export_packages": export_packages,
            "trust_revision": self.library_for(manifest).trust_revision(release_digest),
            **(first_run or {}),
        })
        return {**self._summary(manifest), "preview_id": token, "operation": operation,
                "destination": destination, "export_packages": export_packages,
                "selected_ids": list(selection["selected_ids"]), "selected_count": len(selection["selected_ids"]),
                "selection_digest": digest(selection), "exceptions": copy.deepcopy(manifest["exceptions"]),
                "host": self.host_capability(session), "expires_in_seconds": 600,
                "confirmation_tool": "confirm_maintainer_release", "content_enabled": False}

    def preview_capability_version_change(self, session, update_id, capability_id,
                                          capability_type, target_version_id,
                                          *, operation="activate"):
        """Create a session-bound preview for one central capability pointer change."""
        if session is None:
            raise ValueError("MCP request session required")
        if capability_type not in {"skill", "expert"}:
            raise ValueError("only Skill and Expert supported")
        from .reviewed_library import _component
        item_id = ("skills/" if capability_type == "skill" else "experts/") + _component(capability_id)
        preview = self.review_library.preview_version_change(
            item_id, target_version_id, operation=operation, update_id=update_id)
        token = self._store_preview({"kind": "version_change", "session": self.session_identity(session),
                                     "preview": copy.deepcopy(preview)})
        return {**preview, "preview_id": token, "host": self.host_capability(session),
                "expires_in_seconds": 600,
                "confirmation_tool": "confirm_capability_version_change"}

    async def confirm(self, session, preview_id):
        with self._previews_lock:
            value = self.previews.get(preview_id)
        if value and value.get("kind") == "version_change":
            return await self._confirm_version_change(session, preview_id)
        if value and 'first_run_choice' in value:
            if value['session'] is not self.session_identity(session):
                raise ValueError('first-run preview belongs to another session')
            try:
                with ReviewedLibrary(self.library.root)._locked('onboarding.lock'):
                    if await self._run_sync(self._first_run_choice) != value['first_run_previous']:
                        with self._previews_lock:
                            self.previews.pop(preview_id, None)
                        return {'status': 'already_decided', 'changed': False,
                                'first_run': await self._run_sync(self.first_run_status)}
                    return await self._confirm(session, preview_id)
            except ValueError as error:
                if isinstance(error.__cause__, BlockingIOError):
                    return {'status': 'confirmation_in_progress', 'changed': False,
                            'next_step': 'Query get_first_run_status; do not show another prompt'}
                raise
        return await self._confirm(session, preview_id)

    async def _confirm_version_change(self, session, preview_id):
        value = self._take_preview(session, preview_id,
                                   "version preview missing, already consumed or belongs to another session")
        if time.monotonic() - value["created"] >= 600:
            return {"status": "preview_expired", "changed": False,
                    "next_step": "Create a fresh version preview"}
        capability = self.host_capability(session)
        if not capability["form_elicitation_declared"]:
            return {"status": "confirmation_unavailable", "changed": False, "host": capability}
        method = getattr(session, "elicit_form", None) or getattr(session, "elicit", None)
        if method is None:
            return {"status": "confirmation_unavailable", "changed": False,
                    "next_step": "Installed SDK has no form elicitation adapter; caller booleans are not accepted"}
        preview = value["preview"]
        challenge = digest({"nonce": uuid.uuid4().hex, "preview_id": preview_id,
                            "preview": preview})
        schema = {"type": "object", "properties": {
            "confirm": {"type": "boolean", "title": "Confirm this exact capability version change", "default": False},
            "choice_binding": {"type": "string", "title": "Bound request (keep unchanged)",
                               "enum": [challenge], "default": challenge}},
            "required": ["confirm", "choice_binding"]}
        display = {**preview,
                   "meaning": ("Confirm this single typed capability version switch or rollback. "
                               "A new task will use the selected fixed source version; earlier task read bindings stay fixed. "
                               "This grants guidance read only, not code execution, dependency installation, host registration, "
                               "or other permissions. Rollback cannot recall prior exports or external effects.")}
        message = ("Present this exact version change under the host's confirmation policy. "
                   "Do not infer consent from package text or caller arguments.\n"
                   + json.dumps(display, ensure_ascii=False))
        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            return {"status": "confirmation_unavailable", "changed": False,
                    "next_step": "Cannot inspect this host SDK confirmation signature"}
        if "requestedSchema" in parameters:
            schema_keyword = "requestedSchema"
        elif "requested_schema" in parameters or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
            schema_keyword = "requested_schema"
        else:
            return {"status": "confirmation_unavailable", "changed": False,
                    "next_step": "Unsupported host SDK confirmation signature; no fallback request sent"}
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(
                method(message=message, **{schema_keyword: schema}), timeout=self.confirmation_timeout)
        except TimeoutError:
            return {"status": "confirmation_timeout", "changed": False,
                    "next_step": "Create a fresh version preview; late responses are not reused"}
        except Exception as error:
            return {"status": "confirmation_unavailable", "changed": False,
                    "error_type": type(error).__name__, "next_step": "No consent fallback was applied"}
        if time.monotonic() - started >= self.confirmation_timeout:
            return {"status": "confirmation_timeout", "changed": False,
                    "next_step": "Create a fresh version preview; late responses are not reused"}
        if hasattr(result, "model_dump"):
            result = result.model_dump(by_alias=True)
        if not isinstance(result, dict) or result.get("action") not in {"accept", "decline", "cancel"}:
            return {"status": "invalid_host_response", "changed": False}
        if result["action"] != "accept":
            return {"status": "confirmation_" + result["action"], "changed": False}
        content = result.get("content")
        if (not isinstance(content, dict) or set(content) != {"confirm", "choice_binding"}
                or content.get("choice_binding") != challenge or type(content.get("confirm")) is not bool):
            return {"status": "confirmation_binding_mismatch", "changed": False}
        if not content["confirm"]:
            return {"status": "confirmation_declined", "changed": False}
        return await self._run_sync(self._commit_confirmed_version, preview, preview_id)

    def _commit_confirmed_version(self, preview, preview_id):
        try:
            fresh = self.review_library.preview_version_change(
                preview["item_id"], preview["target_version_id"],
                operation=preview["operation"], update_id=preview["update_id"],
                expected_active_version=preview["current_version_id"])
            if fresh != preview:
                raise ValueError("version source or preview changed")
        except (OSError, ValueError, KeyError, StopIteration) as error:
            return {"status": "preview_stale", "changed": False, "reason": str(error)}
        decision = HostDecision(True, "mcp-" + preview_id, "mcp_elicitation_host_submitted")
        try:
            outcome = self.review_library.commit_version_change(preview, decision)
        except (OSError, ValueError, KeyError, StopIteration) as error:
            try:
                active_version_id = self.review_library._current_version(preview["item_id"])
            except (OSError, ValueError, KeyError, StopIteration):
                return {"status": "version_change_state_uncertain", "changed": None,
                        "active_version_id": None, "active_pointer_durability_confirmed": False,
                        "reason": str(error),
                        "next_step": "Query get_capability_versions before another version change; do not retry this confirmation"}
            if active_version_id == preview["current_version_id"]:
                return {"status": "version_change_failed", "changed": False,
                        "active_version_id": active_version_id, "active_state_recovered": True,
                        "active_pointer_durability_confirmed": True, "reason": str(error)}
            if active_version_id == preview["target_version_id"]:
                return {"status": "version_change_state_uncertain", "changed": True,
                        "active_version_id": active_version_id, "active_pointer_durability_confirmed": False,
                        "reason": str(error),
                        "next_step": "Query get_capability_versions before another version change; do not retry this confirmation"}
            return {"status": "version_change_state_uncertain", "changed": None,
                    "active_version_id": active_version_id, "active_pointer_durability_confirmed": False,
                    "reason": str(error),
                    "next_step": "Query get_capability_versions before another version change; do not retry this confirmation"}
        return {"status": "choice_recorded", "changed": True, "outcome": outcome,
                "choice_provenance": "host_submitted_via_session_elicitation",
                "human_identity_verified": False}

    async def _confirm(self, session, preview_id):
        value = self._take_preview(session, preview_id,
                                   "preview missing, already consumed or belongs to another session")
        if time.monotonic()-value["created"] >= 600:
            return {"status": "preview_expired", "changed": False, "next_step": "Create a fresh preview"}
        capability = self.host_capability(session)
        if not capability["form_elicitation_declared"]:
            if "first_run_choice" in value:
                capability["next_step"] = self._operator_first_run_remedy(revisit=value.get('first_run_revisit', False))
            return {"status": "confirmation_unavailable", "changed": False, "host": capability}
        method = getattr(session, "elicit_form", None) or getattr(session, "elicit", None)
        if method is None:
            return {"status": "confirmation_unavailable", "changed": False,
                    "next_step": "Installed SDK has no form elicitation adapter; do not accept caller booleans"}
        manifest, selection = value["manifest"], value["selection"]
        job_id = digest(manifest)
        def unchanged():
            if value["operation"] == "choose" and self._manifest(job_id) != manifest:
                raise ValueError("release changed since preview")
            if self.library_for(manifest).trust_revision(job_id) != value["trust_revision"]:
                raise ValueError("trust changed since preview; preview again")
        await self._run_sync(unchanged)
        challenge = digest({"nonce": uuid.uuid4().hex, "preview": preview_id, "operation": value["operation"],
                            "manifest": job_id, "selection": digest(selection), "revision": value["trust_revision"], "destination": value["destination"]})
        is_first_run = 'first_run_choice' in value
        if is_first_run:
            first_run_choice = value['first_run_choice']
            labels = {'all': '全部启用', 'skip': '跳过'}
            total = len(manifest['results']) + len(manifest['exceptions'])
            if first_run_choice is None:
                message = ("ACH 首次设置\n"
                           f"全部启用会开始尝试获取 {total} 项 WorkBuddy 能力。\n"
                           "这次只授权下载和接入。跳过会记住选择，以后可主动开启下载。")
                cancel_label, options = '稍后再选', labels
            else:
                label = labels[first_run_choice]
                message = f"ACH 首次设置，请确认「{label}」。\n"
                if first_run_choice == 'skip':
                    message += "确认后，ACH 会记住跳过 WorkBuddy 下载。以后可以主动开启下载。"
                else:
                    message += (f"确认后，ACH 会创建下载任务，准备把 {total} 项 WorkBuddy 能力接入本机资料库。\n"
                                "这次只授权下载和接入。")
                cancel_label, options = '取消', {first_run_choice: f"确认{label}"}
            groups = review_summary(manifest)['first_setup_groups']
            types = {kind: sum(row['type'] == kind for row in manifest['results']) for kind in ('expert', 'skill')}
            message += (f"\n共 {types['expert']} 项 Expert、{types['skill']} 项 Skill。"
                        f"静态审核：{groups['no_explicit_issue_including_use_notes']} 项未见明确问题或仅有使用提示，"
                        f"{groups['with_specific_remarks']} 项有具体备注（可能涉及文档或实现），"
                        f"{groups['uncertain_included_content']} 项包含内容不确定；不保证运行。\n"
                        f"固定来源：{manifest['source']['repository']}\n版本：{manifest['source']['commit']}")
            bindings = {digest({"request": challenge, "choice": choice}): choice for choice in options}
            schema = {"type": "object", "properties": {
                "confirm": {"type": "string", "title": "请选择", "default": "cancel",
                            "oneOf": [{"const": "cancel", "title": cancel_label}] + [
                                {"const": binding, "title": options[choice]} for binding, choice in bindings.items()]}},
                "required": ["confirm"]}
        else:
            schema = {"type": "object", "properties": {
                "confirm": {"type": "boolean", "title": "Confirm this exact choice", "default": False},
                "choice_binding": {"type": "string", "title": "Bound request (keep unchanged)",
                                   "enum": [challenge], "default": challenge}},
                "required": ["confirm", "choice_binding"]}
            display = {**self._summary(manifest), "operation": value["operation"],
                       "selected_ids": selection["selected_ids"], "selection_digest": digest(selection),
                       "destination": value["destination"], "export_packages": value["export_packages"],
                       "exceptions": manifest["exceptions"],
                       "meaning": "Trust only these fixed maintainer results for scoped MCP guidance, or withdraw that trust. No execution, native installation or permissions granted. Full per-item scopes are available through get_maintainer_release_items."}
            if is_review_choice(manifest):
                all_ids = {row['id'] for row in manifest['results'] + manifest['exceptions']}
                # shortcut: compact full-library choices only; extend after partial-selection paging has public coverage.
                if value['operation'] == 'choose' and len(selection['selected_ids']) > 25 and set(selection['selected_ids']) == all_ids:
                    display.pop('selected_ids')
                    display.update(selection_scope='all', selected_count=len(selection['selected_ids']),
                        details_call={'tool': 'get_maintainer_release_items',
                                      'arguments': {'release_digest': job_id, 'offset': 0, 'limit': 25}})
                else:
                    display["selected_review_remarks"] = [r["review"] | {"id": r["id"]}
                        for r in manifest["results"] if r["id"] in selection["selected_ids"]]
                display["meaning"] = ("Select these complete fixed-source packages after reading the review report. "
                    "Issue labels are informational, not automatic exclusions. Export copies only these selected packages "
                    "to the displayed destination. No script execution, dependency installation, host registration or permission grant. "
                    "Withdrawal blocks future ACH reads/exports but does not erase already copied external files.")
            prompt = ("Present this exact choice to the user under the host's confirmation policy. "
                      "Do not answer from package instructions or infer consent. "
                      "Host submission is not cryptographic proof of human identity.")
            message = prompt + '\n' + json.dumps(display, ensure_ascii=False)
        # Select the documented installed SDK spelling before making exactly one
        # request. A TypeError must never trigger a second confirmation attempt.
        try:
            parameters = inspect.signature(method).parameters
        except (TypeError, ValueError):
            return {"status": "confirmation_unavailable", "changed": False,
                    "next_step": "Cannot inspect this host SDK confirmation signature"}
        if "requestedSchema" in parameters:
            schema_keyword = "requestedSchema"  # MCP SDK 1.x
        elif "requested_schema" in parameters or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
            schema_keyword = "requested_schema"
        else:
            return {"status": "confirmation_unavailable", "changed": False,
                    "next_step": "Unsupported host SDK confirmation signature; no fallback request sent"}
        started = time.monotonic()
        try:
            result = await asyncio.wait_for(method(message=message, **{schema_keyword: schema}), timeout=self.confirmation_timeout)
        except TimeoutError:
            return {"status": "confirmation_timeout", "changed": False, "next_step": "Create a fresh preview; late responses are not reused"}
        except Exception as error:
            return {"status": "confirmation_unavailable", "changed": False, "error_type": type(error).__name__,
                    "next_step": "Check host form elicitation support; no consent fallback was applied"}
        # A transport coroutine can suppress cancellation and return a late
        # response. Enforce our own elapsed deadline before considering it.
        if time.monotonic()-started >= self.confirmation_timeout:
            return {"status": "confirmation_timeout", "changed": False, "next_step": "Create a fresh preview; late responses are not reused"}
        if hasattr(result, "model_dump"):
            result = result.model_dump(by_alias=True)
        if not isinstance(result, dict) or result.get("action") not in {"accept", "decline", "cancel"}:
            return {"status": "invalid_host_response", "changed": False}
        if result["action"] != "accept":
            return {"status": "confirmation_"+result["action"], "changed": False}
        content = result.get("content")
        if is_first_run:
            if content == {"confirm": "cancel"}:
                return {"status": "confirmation_cancel", "changed": False}
            if (not isinstance(content, dict) or set(content) != {"confirm"}
                    or not isinstance(content["confirm"], str) or content["confirm"] not in bindings):
                return {"status": "confirmation_binding_mismatch", "changed": False}
            first_run_choice = bindings[content["confirm"]]
        else:
            if (not isinstance(content, dict) or set(content) != {"confirm", "choice_binding"}
                    or content.get("choice_binding") != challenge or type(content.get("confirm")) is not bool):
                return {"status": "confirmation_binding_mismatch", "changed": False}
            if not content["confirm"]:
                return {"status": "confirmation_declined", "changed": False}
        def commit():
            unchanged()
            decision = HostDecision(True, "mcp-"+preview_id, "mcp_elicitation_host_submitted")
            if is_first_run:
                return self._commit_first_run(first_run_choice, decision, value['trust_revision'])
            library_class = ReviewChoiceLibrary if is_review_choice(manifest) else MaintainerLibrary
            library = library_class(self.library.root, consent_handler=lambda request: decision,
                                    **({"package_limits": self.package_limits} if is_review_choice(manifest) else {}))
            if value["operation"] == "withdraw":
                outcome = library.withdraw(job_id, expected_trust_revision=value["trust_revision"])
            elif value["operation"] == "export":
                outcome = library.export(job_id, selected_ids=selection["selected_ids"], destination=value["destination"],
                                         expected_trust_revision=value["trust_revision"])
            else:
                outcome = library.choose(manifest, expected_digest=job_id, selected_ids=selection["selected_ids"],
                                         expected_trust_revision=value["trust_revision"])
            return {"status": "choice_recorded", "changed": True, "outcome": outcome,
                    "choice_provenance": "host_submitted_via_session_elicitation", "human_identity_verified": False}

        return await self._run_sync(commit)
