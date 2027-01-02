from __future__ import annotations

import asyncio
import copy
from dataclasses import replace
from functools import partial, wraps
import inspect
from importlib.resources import files as package_files
import json
import logging
from pathlib import Path
import re
import threading
from typing import Any
import uuid

from .. import __version__
from ..capability_resources import read_capability as _get_typed, read_resource
from ..adapters import get_agent_adapter, inspect_agent_status
from ..agent_identity import runtime_agent
from ..feedback import capability_read_metadata, read_usage_metrics, record_usage_report
from ..governance import (
    promote_capability as apply_catalog_promotion,
    promote_prompt_only_cohort as apply_prompt_only_cohort,
    withdraw_capability as apply_catalog_withdrawal,
)
from ..installer import InstallError
from ..package_review import review_response_contract
from ..aliases import alias_page, load_aliases
from ..semantic import LocalEmbeddingProvider, rank_search
from ..planning import resolve_task_response
from ..response_views import Detail, audit_record, card_summary, check_detail, discovery_fields, search_summary
from ..registry.indexer import index_repository
from ..registry.store import AmbiguousCapabilityError, CapabilityStore
from ..reviewed_library import AdmissionBusy, ReviewedLibrary
from ..recommended import RecommendedStart, recommended_profile
from ..source_inventory import list_github_packages
from ..maintainer_results import digest, release_contract
from ..maintainer_library import MaintainerLibrary, _BACKGROUND_WRITER_ATTEMPT, library_contract
from ..review_choice_library import ReviewChoiceLibrary, acquisition_failure_details, acquisition_recovery_token
from ..review_catalog import is_review_choice
from ..release_session import ReleaseSession
from ..remote_git_source import _BACKGROUND_LOCK_FD
from ..source_updates import ReviewChoiceSourceUpdates


# MCP session identifiers bind host confirmations and must not appear in logs.
class _McpSessionLogFilter(logging.Filter):
    _replacement = '[session-redacted]'
    _identifier = re.compile(r'(?<![a-f0-9])[a-f0-9]{32}(?![a-f0-9])', re.IGNORECASE)
    _named = re.compile(r'\b(?:session(?:[ _-]+id)?|terminating session)\s*[:=]\s*(\S+)'
                        r'|\bsession\s+(\S+)(?=\s+(?:crashed|idle timeout)\b)', re.IGNORECASE)

    def filter(self, record):
        if record.name != 'mcp.server' and not record.name.startswith('mcp.server.'):
            return True
        message = record.getMessage()
        exception = record.exc_text or (logging.Formatter().formatException(record.exc_info) if record.exc_info else None)
        is_structured = isinstance(record.msg, dict)
        structured = record.msg if is_structured else {}
        fields = {key: value for key, value in record.__dict__.items()
                  if isinstance(key, str) and key.lower().replace('_', '').replace('-', '') in {'sessionid', 'mcpsessionid'}
                  and isinstance(value, str) and value}
        structured_fields = {key: value for key, value in structured.items()
                             if isinstance(key, str) and key.lower().replace('_', '').replace('-', '') in {'sessionid', 'mcpsessionid'}
                             and isinstance(value, str) and value}
        tokens = {value.strip('\'\"') for text in (message, exception or '')
                  for match in self._named.finditer(text) for value in match.groups() if value} | set(fields.values()) | set(structured_fields.values())
        if not tokens and not self._identifier.search(message) and not (exception and self._identifier.search(exception)):
            return True

        def redact(text):
            for token in tokens:
                if token:
                    text = text.replace(token, self._replacement)
            return self._identifier.sub(self._replacement, text)

        safe = copy.copy(record)
        safe.msg = ({key: self._replacement if key in structured_fields else redact(value) if isinstance(value, str) else value
                     for key, value in structured.items()} if is_structured else redact(message))
        safe.args = ()
        safe.exc_text = redact(exception) if exception else None
        safe.exc_info = None
        for key in fields:
            setattr(safe, key, self._replacement)
        return safe


_MCP_SESSION_LOG_FILTER = _McpSessionLogFilter()


def _read_only_tool_options() -> dict[str, Any]:
    """Return MCP annotations that let clients distinguish safe read calls."""

    try:
        from mcp.types import ToolAnnotations
    except ImportError:
        try:
            from mcp_types import ToolAnnotations
        except ImportError:
            return {}
    return {
        "annotations": ToolAnnotations(
            readOnlyHint=True,
            destructiveHint=False,
            idempotentHint=True,
            openWorldHint=False,
        )
    }


def _write_tool_options() -> dict[str, Any]:
    """Return MCP annotations for explicit, non-idempotent mutations."""

    try:
        from mcp.types import ToolAnnotations
    except ImportError:
        try:
            from mcp_types import ToolAnnotations
        except ImportError:
            return {}
    return {
        "annotations": ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=False,
        )
    }



def _import_world_options() -> dict[str, Any]:
    """Import may fetch a user-selected public URL; never label that operation closed-world."""
    try:
        from mcp.types import ToolAnnotations
    except ImportError:
        try:
            from mcp_types import ToolAnnotations
        except ImportError:
            return {}
    return {"annotations":ToolAnnotations(readOnlyHint=False,destructiveHint=False,idempotentHint=False,openWorldHint=True)}

def _capability_read_contract() -> dict[str, Any]:
    """Return the stable, machine-readable contract for ACH capability reads."""

    return {
        "contract_id": "ach.capability-read",
        "contract_version": "2.0.0",
        "server_version": __version__,
        "mcp": {
            "protocol_version": "client_and_sdk_select_initialize_or_per_request_protocol",
            "transports": ["stdio", "streamable-http"],
            "supported_sdk_major_versions": [1, 2],
            "modern_confirmation": "not_yet_verified_for_protocols_without_server_backchannel",
            "tool_schemas": "discover_with_tools_list",
        },
        "call_direction": "mcp_client_calls_ach_tools",
        "contract_tool": "get_capability_read_contract",
        "identity": {
            "agent_argument": "optional_caller_supplied_label",
            "verified": False,
            "used_as_authorization": False,
            "profile_aliases_return_the_normalized_caller_label": True,
        },
        "authentication": {
            "http_server_authentication": "not_provided",
            "default_http_bind": {"host": "127.0.0.1", "port": 8000, "path": "/mcp"},
            "custom_http_bind_requires_external_access_control": True,
            "client_headers_are_not_validated_by_ach": True,
        },
        "read_tools": [
            "search_capabilities",
            "get_capability_card",
            "get_workflow",
            "get_expert_playbook",
            "inspect_skill",
            "read_capability_resource",
            "inspect_agent",
            "resolve_task",
        ],
        "other_read_tools": ["list_capability_aliases", "get_first_run_status", "get_usage_metrics", "get_package_import_contract", "get_package_review_request", "read_reviewed_capability", "get_recommended_profile", "get_recommended_review_queue", "list_source_packages", "get_maintainer_release_contract", "get_maintainer_library_contract", "get_maintainer_library_status", "get_maintainer_acquisition_progress", "get_source_update_status", "get_source_update_items", "get_capability_versions", "list_maintainer_releases", "get_maintainer_release_items", "get_functional_catalog", "get_maintainer_host_confirmation", "preview_maintainer_release", "preview_capability_version_change", "preview_first_run"],
        "first_run": {"next_tool": "get_first_run_status", "guide_field": "onboarding_guide",
                      "source_inventory_tool": "list_source_packages", "acquisition_start_tool": "start_maintainer_acquisition",
                      "recommended_ten_is_total_capacity": False},
        "response_changes": {"search_capabilities": "short items by default, detail=full for deduplicated evidence",
                             "get_capability_card": "summary by default with a version-bound read when available, detail=full for audit metadata",
                             "resolve_task": "summary by default; detail=full for rejection evidence; scores rank within each type",
                             "get_maintainer_library_status": "verified summary by default; request bounded pages with summary_only=false",
                             "resume_maintainer_release": "review-choice jobs are scheduled in the background with the same recovery checks as start_maintainer_acquisition"},
        "task_continuation": {"next_call_location": "selected[].next_call", "read_is_task_completion": False,
                              "verify_read_binding": "selected[].read_binding (source-specific expected fields)", "authority": "existing_user_task_scope_only"},
        "read_semantics": {
            "reads_change_usage_or_catalog_state": False,
            "get_capability_card_returns_body": False,
            "search_and_typed_reads_may_return_body": True,
            "resolve_task_executes_or_installs": False,
            "startup_rebuilds_derived_registry_cache": True,
            "source_of_truth": "library_files",
        },
        "capability_versioning": {
            "query_tool": "get_capability_versions",
            "preview_tool": "preview_capability_version_change",
            "confirmation_tool": "confirm_capability_version_change",
            "active_map_scope": "one typed capability ID per atomic switch",
            "new_tasks": "resolve/search/read use the active source version",
            "existing_tasks": "read_binding pins the original manifest digest and source version",
            "review": "new source versions are unreviewed and inherit no previous review or execution permissions",
            "rollback": "changes the central pointer and cannot recall exports or external effects",
            "withdrawal": "withdrawing a source release blocks its derived versions from resolve, search, typed reads, resource reads and feedback; bytes and history remain",
            "sync_failure": "if pointer replacement is visible but directory sync fails, return the current pointer and require a fresh versions query before another change",
            "execution_authorized": False,
        },
        "errors": {
            "missing_capability_or_invalid_input": "MCP tool error; error text is not a versioned field",
            "transport_or_process_failure": "reported by MCP client; reinitialize and rediscover tools",
            "retry": "retry idempotent read calls only after reconnect",
            "do_not_retry_automatically": [
                "prepare_package_import",
                "prepare_workbuddy_library",
                "prepare_recommended_library",
                "submit_package_review",
                "submit_package_reviews",
                "report_usage",
                "promote_capability",
                "promote_prompt_only_cohort",
                "withdraw_capability",
                "install_skill",
                "confirm_maintainer_release",
                "choose_maintainer_release",
                "resume_maintainer_release",
                "start_maintainer_acquisition",
                "prepare_source_update",
                "confirm_capability_version_change",
                "withdraw_maintainer_release",
            ],
        },
        "recovery": {
            "client_owns_session": True,
            "expired_http_session": (
                "On a session 404 or closed standalone SSE stream, discard the cached connector and "
                "initialize a fresh session. Rediscover tools and repeat only the required idempotent read."
            ),
            "ach_persists_or_resumes_client_session": False,
            "resume_policy": "exact_session_id_only_for_legacy_protocols",
            "modern_protocol": "no_protocol_level_sessions",
            "steps": ["reconnect", "initialize_or_discover_as_required", "tools_list", "repeat_required_read"],
        },
        "versioning": {
            "major": "breaking tool, identity, authentication, or error semantics",
            "minor": "additive tools or fields",
            "patch": "clarification without behavior change",
            "unknown_major_policy": "fail_closed",
        },
    }


class McpDependencyError(RuntimeError):
    """The optional MCP transport is unavailable in this Python environment."""


def create_server(
    root: Path,
    *,
    codex_home: Path | None = None,
    hermes_skills_root: Path | None = None,
    maintainer_consent_handler=None,
    maintainer_release_paths=(),
    review_package_limits=None,
    embedding_provider: LocalEmbeddingProvider | None = None,
) -> Any:
    """Create the optional MCP server without importing MCP at Registry import time."""

    instructions = (
        "Call get_first_run_status on connection. Introduce WorkBuddy only when introduction_required is true; "
        "do not load its catalog during ordinary tasks. To offer the initial choice, call preview_first_run "
        "without a choice, then confirm_maintainer_release so the user can choose once in the current client. "
        "Confirming a new all choice starts acquisition of the fixed source; report its receipt and do not start it again. "
        "later check get_maintainer_acquisition_progress before any further action; "
        "A failed or interrupted acquisition is not retried automatically; its recovery token prevents replay, not substitutes for consent. "
        "For natural-language tasks, call resolve_task with the complete request before any keyword lookup. "
        "Follow resolve_task next_call entries and complete the original task within existing permissions."
    )
    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        try:
            from mcp.server import MCPServer
        except ImportError:
            import shlex
            import sys

            command = shlex.join([sys.executable, "-m", "pip", "install", "mcp==1.29.0"])
            raise McpDependencyError(f"MCP support is optional. To enable it, run:\n{command}") from exc

        # MCP 2.x renamed FastMCP to MCPServer and removed the json_response
        # constructor option. The tool registration surface is otherwise the
        # same for this adapter, so keep one implementation path.
        server = MCPServer(
            name="Agent Capability Hub",
            description=instructions,
            version=__version__,
        )
    else:
        server = FastMCP("Agent Capability Hub", json_response=True, instructions=instructions)
        # SDK 1.x exposes the protocol version on its low-level Server, not
        # the FastMCP constructor. Keep this compatibility seam here.
        server._mcp_server.version = __version__

    for name in ('mcp.server.streamable_http', 'mcp.server.streamable_http_manager'):
        logging.getLogger(name).addFilter(_MCP_SESSION_LOG_FILTER)
    # shortcut: private handlers added later need their own filter when custom logging is introduced.
    mcp_loggers = [logging.getLogger()] + [logger for name, logger in logging.Logger.manager.loggerDict.copy().items()
                   if (name == 'mcp' or name.startswith('mcp.server')) and isinstance(logger, logging.Logger)]
    for logger in mcp_loggers:
        for handler in logger.handlers:
            handler.addFilter(_MCP_SESSION_LOG_FILTER)

    try:
        from mcp.server.fastmcp import Context as MCPContext
    except ImportError:
        try:
            from mcp.server.mcpserver import Context as MCPContext
        except ImportError:
            MCPContext = Any  # Test doubles / old SDK: session tools fail closed without context.
    from anyio import CapacityLimiter, to_thread

    disk_slots = CapacityLimiter(2)
    card_slots = CapacityLimiter(4)
    audit_slot = CapacityLimiter(1)
    write_slot = CapacityLimiter(1)

    def off_loop(function, *, limiter=disk_slots):
        @wraps(function)
        async def call(*args, **kwargs):
            return await to_thread.run_sync(partial(function, *args, **kwargs), limiter=limiter)
        return call

    def discovery(function, *, limiter=disk_slots):
        def encode(*args, **kwargs):
            result = function(*args, **kwargs)
            # Keep the SDK's output schema and both client representations.
            # The default indented text copy alone adds several KB per page.
            try:
                from mcp.types import CallToolResult, TextContent
            except ImportError:
                from mcp_types import CallToolResult, TextContent
            text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            return CallToolResult(content=[TextContent(type="text", text=text)], structuredContent=result)

        # Keep JSON encoding for large audits in the same worker as the lookup.
        return wraps(function)(off_loop(encode, limiter=limiter))

    offload_write = partial(off_loop, limiter=write_slot)

    release_session = ReleaseSession(root, maintainer_release_paths, package_limits=review_package_limits,
                                     run_sync=to_thread.run_sync)
    maintainer_library = MaintainerLibrary(root, consent_handler=maintainer_consent_handler)
    review_library = ReviewChoiceLibrary(root, consent_handler=maintainer_consent_handler, package_limits=review_package_limits)
    review_library.prepare_discovery()
    source_updates = ReviewChoiceSourceUpdates(review_library)
    background_acquisitions: dict[str, threading.Thread] = {}
    background_failures: dict[str, dict[str, Any]] = {}
    def job_library(job_id):
        return review_library if (review_library._job(job_id) / "manifest.json").exists() else maintainer_library
    def selected_job_id(job_id):
        if job_id is not None:
            return job_id
        first_run = release_session.first_run_status()
        if first_run.get('decision') != 'all' or not first_run.get('job_id'):
            raise ValueError('no selected first-run job; specify job_id explicitly')
        return first_run['job_id']
    def managed_card(capability_id, capability_type=None):
        try:
            return review_library.card(capability_id, capability_type)
        except AdmissionBusy:
            raise
        except (OSError, ValueError, KeyError, StopIteration):
            return maintainer_library.card(capability_id, capability_type)
    read_only_tool_options = _read_only_tool_options()
    write_tool_options = _write_tool_options()

    @server.tool(**read_only_tool_options)
    def get_capability_read_contract() -> dict[str, Any]:
        """Describe the versioned, read-only ACH capability interface."""
        return _capability_read_contract()

    @server.tool(**read_only_tool_options)
    @off_loop
    def get_first_run_status() -> dict[str, Any]:
        """Read the shared first-use state and bounded summary; never fetch assets."""
        return release_session.first_run_status()

    database_path = root / "registry" / "capabilities.db"
    with CapabilityStore(database_path) as store:
        # Rebuilding at server creation also repairs a database created by an
        # older schema version; the file-backed catalog remains authoritative.
        store.rebuild(index_repository(root))

    @server.tool(**read_only_tool_options)
    @discovery
    def list_capability_aliases(offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """只读分页查看本地自定义别名。用 ach alias 在本机管理，不授权执行。"""
        return alias_page(root, offset, limit)

    @server.tool(**read_only_tool_options)
    @discovery
    def search_capabilities(
        query: str,
        types: list[str] | None = None,
        domains: list[str] | None = None,
        statuses: list[str] | None = None,
        readiness: list[str] | None = None,
        limit: int = 20,
        detail: Detail = "summary",
    ) -> dict[str, Any]:
        """按关键词、显示名、别名或中英文用途检索。整句任务请直接使用 resolve_task。

        默认返回短卡片，next_call 查看单项目录卡。核对来源与审查证据时传 detail="full"。
        Results are for discovery only. Check requirements and permissions before use.
        """
        check_detail(detail)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("search limit must be 1..100")
        filters = dict(types=types, domains=domains, statuses=statuses, readiness=readiness)
        return review_library.discover(lambda view: search_page(view, query, filters, limit, detail))

    def search_page(view, query, filters, limit, detail):
        types, domains = filters["types"], filters["domains"]
        statuses, readiness = filters["statuses"], filters["readiness"]
        aliases = load_aliases(root)
        active = review_library._active_state()
        active_keys = {("skill" if path.startswith("skills/") else "expert", path.split("/", 1)[1])
                       for path in active["items"]}
        with CapabilityStore(database_path) as store:
            indexed = store.search_candidates(query, **filters)
            review = [replace(row, literal=review_library._matches_query(row.card, row.card, query))
                      for row in view.rows
                      if (not types or row.capability.type in types)
                      and (not statuses or row.capability.catalog_status in statuses)
                      and (not domains or set(domains).intersection(row.capability.domains))
                      and (not readiness or row.capability.readiness in readiness)]
            maintained = maintainer_library.search(query, **filters, _candidates=True)
            if review_library._active_state() != active:
                raise ValueError("active capability versions changed during search")
            # Resolve identity before ranking. Stale indexed copies must never mask active versions.
            pool = {}
            for source in (indexed, review, maintained):
                for row in source:
                    key = row.capability.type, row.capability.id
                    if key not in active_keys or source is review:
                        pool.setdefault(key, row)
            results = []
            for row in rank_search(query, list(pool.values()), limit, aliases, embedding_provider):
                if row.card is not None:
                    results.append(copy.deepcopy(row.card))
                else:
                    cap = store.get(row.capability.id, row.capability.type, include_body=detail == "full")
                    if cap is None:
                        raise ValueError("catalog changed during search")
                    results.append(cap.to_catalog_dict() if detail == "summary" else cap.to_dict())
                item = results[-1]
                view = search_summary(item) if detail == "summary" else audit_record(item)
                results[-1] = {**view, **discovery_fields(item)}
        if detail == "summary":
            return {"items": results, "returned": len(results),
                    "execution_authorized": False,
                    "hint": ("摘要省略未知状态。detail_required 表示仅显示部分信息，使用前请查详情核对依赖和审查备注。" if results else
                             "没有找到匹配项；可以尝试更短的关键词或使用 resolve_task 描述任务。")}
        return {"items": results, "returned": len(results),
                "hint": None if results else "没有找到匹配项；可以尝试更短的关键词或使用 resolve_task 描述任务。"}

    def lookup_card(capability_id, capability_type, agent):
        with CapabilityStore(root / "registry" / "capabilities.db") as store:
            result = store.get(capability_id, capability_type, include_body=False)
        active_items = review_library._active_state()["items"]
        if capability_type in {"skill", "expert"}:
            item_id = ("skills/" if capability_type == "skill" else "experts/") + capability_id
            if item_id in active_items:
                return review_library.card(capability_id, capability_type)
        elif capability_type is None:
            active_matches = [item_id for item_id in active_items
                              if item_id.split("/", 1)[1] == capability_id]
            if len(active_matches) > 1:
                raise AmbiguousCapabilityError(
                    f"capability id {capability_id!r} is used by multiple types; specify capability_type")
            if len(active_matches) == 1:
                active_type = "skill" if active_matches[0].startswith("skills/") else "expert"
                if result is not None and result.type != active_type:
                    raise AmbiguousCapabilityError(
                        f"capability id {capability_id!r} is used by multiple types; specify capability_type")
                return review_library.card(capability_id, active_type)
        if result is None:
            return managed_card(capability_id, capability_type)
        return {**result.to_catalog_dict(), **capability_read_metadata(result, agent)}

    @server.tool(**read_only_tool_options)
    @partial(discovery, limiter=card_slots)
    def get_capability_card(
        capability_id: str, capability_type: str | None = None, agent: str | None = None,
        detail: Detail = "summary",
    ) -> dict[str, Any]:
        """无正文目录卡。默认短卡片。核对完整来源、依赖或审查时用 detail="full"。

        Follow next_call with the supplied binding. Read pages until next_offset is null.
        Reading does not grant execution permission or record use.
        """
        check_detail(detail)
        row = lookup_card(capability_id, capability_type, agent)
        return card_summary(row, agent) if detail == "summary" else {**audit_record(row), **discovery_fields(row)}

    @server.tool(**read_only_tool_options)
    @off_loop
    def get_usage_metrics(
        capability_id: str | None = None,
        capability_type: str | None = None,
        agent: str | None = None,
        window_days: int = 30,
    ) -> dict[str, Any]:
        """Read local usage metrics and advisory promotion evidence."""
        return read_usage_metrics(
            root,
            capability_id=capability_id,
            capability_type=capability_type,
            agent=agent,
            window_days=window_days,
        )

    @server.tool(**read_only_tool_options)
    @off_loop
    def get_workflow(workflow_id: str, agent: str | None = None) -> dict[str, Any]:
        """Return a complete Workflow body and its metadata."""
        return audit_record(_get_typed(root, workflow_id, "workflow", agent))

    @server.tool(**read_only_tool_options)
    @off_loop
    def get_expert_playbook(expert_id: str, agent: str | None = None) -> dict[str, Any]:
        """Return an Expert Playbook without changing the calling Agent's persona."""
        return audit_record(_get_typed(root, expert_id, "expert", agent))

    @server.tool(**read_only_tool_options)
    @off_loop
    def inspect_skill(skill_id: str, agent: str | None = None) -> dict[str, Any]:
        """Return Skill source, permissions, compatibility, trust, and body metadata; pass the ID as skill_id."""
        return audit_record(_get_typed(root, skill_id, "skill", agent))

    @server.tool(**read_only_tool_options)
    @off_loop
    def read_capability_resource(capability_id: str, capability_type: str, read_binding: dict[str, Any],
                                 path: str | None = None, offset: int = 0, limit: int = 8192,
                                 encoding: str = "utf-8", agent: str | None = None) -> dict[str, Any]:
        """Read a version-bound page or relative resource; binary requires explicit base64, never execute."""
        return read_resource(root, capability_id, capability_type, read_binding, path=path,
                             offset=offset, limit=limit, encoding=encoding, agent=agent)

    @server.tool(**read_only_tool_options)
    @off_loop
    def inspect_agent(agent: str) -> dict[str, Any]:
        """Read the registered Agent Adapter status without changing the filesystem."""
        return inspect_agent_status(
            agent,
            home=codex_home,
            hermes_skills_root=hermes_skills_root,
        )

    try:
        from pydantic import AliasChoices, Field
    except ImportError:
        task_text_input = inspect.Parameter.empty  # MCP test doubles do not require Pydantic.
    else:
        task_text_input = Field(
            description="The user's task in their own words.",
            validation_alias=AliasChoices("task_text", "task"),
        )

    @server.tool(**read_only_tool_options)
    @discovery
    def resolve_task(
        task_text: str = task_text_input,
        agent: str | None = None,
        include_pilot: bool = False,
        detail: Detail = "summary",
    ) -> dict[str, Any]:
        """自然语言任务的首选入口。用 task_text 传入完整任务。

        默认返回简版计划，detail="full" 查看完整理由。score 只在同类型内排序。
        Follow selected next_call entries to read guidance; pilot assets require explicit opt-in.
        """
        return review_library.discover(lambda view: resolve_task_response(
            root,
            task_text,
            embedding_provider=embedding_provider,
            discovery=view,
            agent=agent,
            include_pilot=include_pilot,
            detail=detail,
            codex_home=codex_home,
            hermes_skills_root=hermes_skills_root,
        ))


    @server.tool(**read_only_tool_options)
    def get_maintainer_release_contract() -> dict[str, Any]:
        """Describe experimental pure result validation; no download, trust persistence or admission."""
        return release_contract()

    @server.tool(**read_only_tool_options)
    def get_maintainer_library_contract() -> dict[str, Any]:
        """Describe C local-only trials and the separately configured trusted host adapter."""
        legacy = library_contract(consent_available=maintainer_consent_handler is not None)
        return {**legacy, "contract_version": "0.5.0", "legacy_fields_scope": "Original strict/declaration modes only",
                "review_choice": {"schema": "ach.review-choice/1", "stage": "complete_package_user_choice",
                    "classification_is_not_blocking": True, "initial_report": "Read catalog and report exclusive review groups before user selection",
                    "acquisition": "Complete selected regular files and binaries from the pinned commit; source tree and every blob verified",
                    "package_limits": {"max_files": 10000, "max_package_bytes": 512*1024**2, "max_file_bytes": 128*1024**2, **(review_package_limits or {})},
                    "start_tool": "start_maintainer_acquisition", "progress_tool": "get_maintainer_acquisition_progress",
                    "background_scope": "survives client reconnect while this server runs; server shutdown can interrupt; no automatic retry",
                    "recovery": "after reviewing the stopped attempt, pass its progress recovery_token as after_attempt; token binds state and is not consent",
                    "verified_status_tool": "get_maintainer_library_status",
                    "guide_limit_bytes": 8000000, "unsupported": ["symlinks", "submodules", "LFS pointers", "host registration", "dependency installation", "script execution"],
                    "export": "preview_maintainer_release operation=export scope=selected destination=absolute directory; confirm_maintainer_release binds a new host choice",
                    "destination_layout": "destination/{skills,experts}/asset-id; not automatic host activation",
                    "withdrawal": "Blocks future reads/exports from this source job and derived V2 versions; retains managed data and cannot recall external copies",
                    "execution_authorized": False}}

    @server.tool(**read_only_tool_options)
    @off_loop
    def list_maintainer_releases() -> dict[str, Any]:
        """Discover operator-configured release documents; no trust or fetching."""
        return release_session.list_releases()

    @server.tool(**read_only_tool_options)
    @off_loop
    def get_maintainer_release_items(release_digest: str, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """Page fixed publisher results and readable scopes, not source bodies."""
        return release_session.items(release_digest, offset, limit)

    @server.tool(**read_only_tool_options)
    @off_loop
    def get_functional_catalog(release_digest: str, offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """Explicitly page source purpose metadata; missing declarations stay unknown, no downloads."""
        page = release_session.functional_catalog(release_digest, offset, limit)
        return {**page, "items": [audit_record(item) for item in page["items"]]}

    def get_maintainer_host_confirmation(ctx: Any = None) -> dict[str, Any]:
        """Read this session's declared form support; never authenticates a human."""
        return release_session.host_capability(getattr(ctx, "session", None))

    def preview_maintainer_release(release_digest: str, scope: str = "all", selected_ids: list[str] | None = None,
                                   operation: str = "choose", destination: str | None = None, ctx: Any = None) -> dict[str, Any]:
        """Create a volatile session-bound preview; no durable trust or admission."""
        return release_session.preview(getattr(ctx, "session", None), release_digest, scope, selected_ids, operation, destination)

    def preview_first_run(choice: str | None = None, revisit: bool = False, ctx: Any = None) -> dict[str, Any]:
        """Omit choice to show both options once via confirm_maintainer_release. Revisit only at the user's request."""
        return release_session.preview_first_run(getattr(ctx, "session", None), choice, revisit)

    async def confirm_maintainer_release(preview_id: str, ctx: Any = None) -> dict[str, Any]:
        """Ask for the exact host choice. A newly confirmed first-run all starts its fixed GitHub acquisition."""
        result = await release_session.confirm(getattr(ctx, "session", None), preview_id)
        first_run = result.get("first_run", {})
        if result["status"] == "choice_recorded" and first_run.get("decision") == "all":
            job_id = first_run["job_id"]
            try:
                result["acquisition"] = await start_maintainer_acquisition(job_id, fetch_remote=True)
            except (OSError, ValueError, KeyError) as error:
                result["acquisition"] = {"status": "start_failed", "job_id": job_id,
                                         "reason": str(error), "next_tool": "get_maintainer_acquisition_progress"}
        outcome = result.get("outcome")
        if isinstance(outcome, dict) and isinstance(outcome.get("status"), dict) and "items" in outcome["status"]:
            outcome["status"] = status_page(outcome["status"])
        return result

    for function, options in ((preview_first_run, read_only_tool_options),
                              (get_maintainer_host_confirmation, read_only_tool_options),
                              (preview_maintainer_release, {**read_only_tool_options, "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}}),
                              (confirm_maintainer_release, _import_world_options())):
        # Bind the actual optional SDK Context type without exposing a caller-settable context argument.
        function.__annotations__["ctx"] = MCPContext
        server.tool(**options)(function if inspect.iscoroutinefunction(function)
                               or function is get_maintainer_host_confirmation else off_loop(function))

    def status_page(value, *, summary_only=True, offset=0, limit=20, state=None, expected_revision=None):
        if (type(summary_only) is not bool or type(offset) is not int or offset < 0
                or type(limit) is not int or not 1 <= limit <= 100
                or (state is not None and (not isinstance(state, str) or not state or len(state) > 100))
                or (expected_revision is not None and not isinstance(expected_revision, str))):
            raise ValueError("invalid status page parameters")
        if summary_only and (offset or state is not None or expected_revision is not None):
            raise ValueError("status filters and offsets require summary_only=false")
        items = value.pop("items")
        value.update(items_total=len(items), details_tool="get_maintainer_library_status",
                     details_arguments={"summary_only": False})
        if summary_only:
            return value
        fields = ("id", "type", "state", "reason", "content_enabled", "package_configured",
                  "guide_available", "guidance_unavailable_reason", "filesystem_verified",
                  "acquisition_outcome", "content_identity", "source_file_count", "source_bytes",
                  "execution_authorized")
        compact = [{field: item[field] for field in fields if field in item} for item in items]
        revision = digest({"job_id": value["job_id"], "state": state, "items": compact})
        if offset and expected_revision is None:
            raise ValueError("items revision is required after the first page")
        if expected_revision is not None and expected_revision != revision:
            raise ValueError("status changed since the previous page; restart pagination")
        selected = [item for item in compact if state is None or item["state"] == state]
        value.update(items_total=len(selected), items=selected[offset:offset + limit],
                     items_revision=revision, next_offset=offset + limit if offset + limit < len(selected) else None)
        return value

    def apply_volatile_failure(job_id, result):
        failure = background_failures.get(job_id)
        progress = result.get("acquisition_progress", {})
        if (failure is not None and failure["attempt_id"] == progress.get("attempt_id") == progress.get("writer_attempt")
                and progress.get("writer_active") is False and progress.get("background_active") is False
                and progress.get("phase") != "selection_inactive"):
            result["background_worker"] = failure["details"]
            progress.update(phase="worker_failed", interrupted_phase=None)
            result.pop("recovery_token", None)
        return result

    @server.tool(**read_only_tool_options)
    async def get_maintainer_library_status(job_id: str | None = None, summary_only: bool = True,
                                            offset: int = 0, limit: int = 20,
                                            state: str | None = None,
                                            expected_revision: str | None = None) -> dict[str, Any]:
        """Verify files and trust; omit job_id for the selected first-run job. Default to a summary; set summary_only=false for pages of up to 100 items. Pass items_revision as expected_revision on later pages; state filters exact item state."""
        job_id = await asyncio.to_thread(selected_job_id, job_id) if job_id is None else job_id
        def verified_status():
            value = apply_volatile_failure(job_id, job_library(job_id).status(job_id))
            return status_page(value, summary_only=summary_only, offset=offset, limit=limit,
                               state=state, expected_revision=expected_revision)
        return await to_thread.run_sync(verified_status, limiter=audit_slot)

    @server.tool(**read_only_tool_options)
    async def get_maintainer_acquisition_progress(job_id: str | None = None) -> dict[str, Any]:
        """Read lightweight progress; omit job_id for the selected first-run job. Counts are not fresh filesystem verification."""
        job_id = await asyncio.to_thread(selected_job_id, job_id) if job_id is None else job_id
        progress = getattr(job_library(job_id), "progress", None)
        if progress is None:
            raise ValueError("lightweight progress requires a review-choice job; use get_maintainer_library_status")
        result = await asyncio.to_thread(progress, job_id)
        worker = background_acquisitions.get(job_id)
        if worker is not None:
            result["background_worker"] = {"state": "scheduled_or_running"}
            result.pop("recovery_token", None)
            if result["acquisition_progress"]["interrupted_phase"] == "scheduled":
                result["acquisition_progress"].update(phase="scheduled", interrupted_phase=None)
        return apply_volatile_failure(job_id, result)

    @server.tool(**write_tool_options)
    @offload_write
    def choose_maintainer_release(manifest: dict[str, Any], expected_digest: str, selected_ids: list[str]) -> dict[str, Any]:
        """Ask the preconfigured trusted host to confirm the displayed release and scope."""
        result = (review_library if is_review_choice(manifest) else maintainer_library).choose(manifest, expected_digest=expected_digest, selected_ids=selected_ids)
        result["status"] = status_page(result["status"])
        return result

    @server.tool(**_import_world_options())
    async def resume_maintainer_release(job_id: str, local_repository: str | None = None,
                                  projection_directory: str | None = None, max_items: int | None = None,
                                  fetch_remote: bool = False, after_attempt: str | None = None) -> dict[str, Any]:
        """Review-choice jobs use the background start and recovery checks; older job types retain synchronous behavior."""
        library = job_library(job_id)
        if library is review_library:
            if projection_directory is not None:
                raise ValueError("review choice does not support projection overrides")
            return await start_maintainer_acquisition(job_id, local_repository=local_repository, max_items=max_items,
                                                      fetch_remote=fetch_remote, after_attempt=after_attempt)
        if after_attempt is not None:
            raise ValueError("recovery tokens require a review-choice job")
        value = await asyncio.to_thread(library.resume, job_id, local_repository=local_repository,
                                        projection_directory=projection_directory, max_items=max_items, fetch_remote=fetch_remote)
        return status_page(value)

    @server.tool(**_import_world_options())
    async def start_maintainer_acquisition(job_id: str, local_repository: str | None = None,
                                           max_items: int | None = None, fetch_remote: bool = False,
                                           after_attempt: str | None = None) -> dict[str, Any]:
        """Start the exact job_id returned by progress. A scheduled reply includes attempt_id for matching later progress. Remote fetch requires authorization and fetch_remote=true. After failure, pass the reviewed recovery_token as after_attempt."""
        if type(fetch_remote) is not bool or (max_items is not None and (type(max_items) is not int or max_items < 1)):
            raise ValueError("explicit fetch boolean and positive item limit required")
        if job_id in background_acquisitions:
            return {"job_id": job_id, "status": "already_running"}
        if background_acquisitions:
            return {"job_id": job_id, "status": "writer_busy_or_unknown"}
        await asyncio.to_thread(review_library._load, job_id)
        background_lock = review_library.background_lock(job_id)
        try:
            background_fd = background_lock.__enter__()
        except ValueError as error:
            if isinstance(error.__cause__, BlockingIOError):
                return {"job_id": job_id, "status": "already_running"}
            raise
        handed_off = False

        def prepare():
            try:
                with review_library._locked():
                    job, manifest, selection = review_library._load(job_id)
                    if not selection["accepted"]:
                        raise ValueError("release selection is not active")
                    path = review_library._safe(job / "progress.json")
                    records = review_library._read_json(path) if path.exists() else {}
                    run = records.get("_acquisition", {})
                    volatile = background_failures.get(job_id)
                    if volatile is not None and volatile["attempt_id"] == run.get("attempt_id") == run.get("writer_attempt"):
                        return {"job_id": job_id, "status": "inspection_required",
                                "reason": "background_failure_could_not_be_saved",
                                "next_tool": "get_maintainer_library_status"}
                    fallback = "progress_metadata_unavailable" if any(i in records for i in selection["selected_ids"]) else "not_started"
                    phase = run.get("phase", fallback)
                    if phase == "complete":
                        acquisition = review_library._read_live_json(review_library._safe(job / "acquisition.json"))
                        counts, _ = review_library._progress_counts(manifest, selection, records, acquisition)
                        phase = review_library._completion_phase(phase, counts)
                    failure = review_library._background_failure(job_id, run)
                    if failure is not None:
                        phase = "worker_failed"
                    if phase == "complete":
                        verified = review_library._status_while_locked(job_id)
                        if verified["acquisition_counts"] != counts:
                            return {"job_id": job_id, "status": "inspection_required",
                                    "reason": "verified_status_differs_from_receipts",
                                    "next_tool": "get_maintainer_library_status"}
                        return {"job_id": job_id, "status": "already_complete"}
                    if phase != "not_started" and after_attempt is None:
                        return {"job_id": job_id, "status": "review_required", "next_tool": "get_maintainer_acquisition_progress"}
                    if (phase == "not_started" and after_attempt is not None) or (phase != "not_started" and
                            after_attempt != acquisition_recovery_token(job_id, run, failure)):
                        return {"job_id": job_id, "status": "stale_recovery", "next_tool": "get_maintainer_acquisition_progress"}
                    attempt_id = uuid.uuid4().hex
                    review_library._acquisition_progress(job, phase="scheduled", attempt_id=attempt_id,
                                                         writer_attempt=attempt_id, last_error=None)
                    scheduled_run = review_library._read_json(path)["_acquisition"]
                    return {"job_id": job_id, "status": "scheduled", "attempt_id": attempt_id,
                            "scheduled_run": scheduled_run}
            except ValueError as error:
                if str(error) == "an admission writer is active; do not automatically retry writes":
                    return {"job_id": job_id, "status": "writer_busy_or_unknown"}
                raise

        try:
            prepared = await asyncio.to_thread(prepare)
            if prepared["status"] != "scheduled":
                return prepared
            attempt_id = prepared["attempt_id"]

            def run_acquisition():
                token = _BACKGROUND_LOCK_FD.set(background_fd)
                writer_token = _BACKGROUND_WRITER_ATTEMPT.set(attempt_id)
                try:
                    review_library.resume(job_id, local_repository=local_repository,
                                          max_items=max_items, fetch_remote=fetch_remote)
                except Exception as error:
                    text = str(error)
                    reason = ("source_override_refused" if text == "remote identity cannot be replaced by a local repository or cache URI"
                              else "invalid_source_options" if text == "local source cannot use remote transport"
                              else "writer_busy" if text == "an admission writer is active; do not automatically retry writes"
                              else "local_io_failure" if isinstance(error, OSError) else "unexpected_failure")
                    try:
                        review_library.record_background_failure(job_id, attempt_id, reason,
                            observed_run=prepared["scheduled_run"] if reason == "writer_busy" else None)
                    except (OSError, ValueError, KeyError):
                        background_failures[job_id] = {"attempt_id": attempt_id,
                            "details": {**acquisition_failure_details(reason), "persisted": False}}
                finally:
                    _BACKGROUND_WRITER_ATTEMPT.reset(writer_token)
                    _BACKGROUND_LOCK_FD.reset(token)
                    background_lock.__exit__(None, None, None)
                    background_acquisitions.pop(job_id, None)

            background_failures.pop(job_id, None)
            worker = threading.Thread(target=run_acquisition, daemon=True)
            background_acquisitions[job_id] = worker
            try:
                worker.start()
            except BaseException:
                background_acquisitions.pop(job_id, None)
                raise
            handed_off = True
            return {"job_id": job_id, "status": "scheduled", "attempt_id": attempt_id,
                    "next_tool": "get_maintainer_acquisition_progress"}
        finally:
            if not handed_off:
                background_lock.__exit__(None, None, None)

    @server.tool(**_import_world_options())
    async def prepare_source_update(job_id: str, v2_commit: str,
                                    local_repository: str | None = None,
                                    fetch_remote: bool = False) -> dict[str, Any]:
        """Prepare a fixed V2 in isolation; explicit fetch only, no approval or activation."""
        return await asyncio.to_thread(source_updates.prepare, job_id, v2_commit,
                                       local_repository=local_repository, fetch_remote=fetch_remote)

    @server.tool(**read_only_tool_options)
    async def get_source_update_status(update_id: str) -> dict[str, Any]:
        """Read the persistent update summary and failure receipt without fetching."""
        return await asyncio.to_thread(source_updates.status, update_id)

    @server.tool(**read_only_tool_options)
    async def get_source_update_items(update_id: str, offset: int = 0,
                                      limit: int = 50) -> dict[str, Any]:
        """Page package changes and version-bound review requirements without fetching."""
        return await asyncio.to_thread(source_updates.items, update_id, offset=offset, limit=limit)

    @server.tool(**read_only_tool_options)
    @off_loop
    def get_capability_versions(capability_id: str, capability_type: str) -> dict[str, Any]:
        """Read verified installed versions, sources, review state, and active pointer."""
        return review_library.versions(capability_id, capability_type)

    def preview_capability_version_change(update_id: str, capability_id: str,
                                          capability_type: str, target_version_id: str,
                                          operation: str = "activate", ctx: Any = None) -> dict[str, Any]:
        """Preview one typed-ID switch or rollback; no pointer change occurs."""
        return release_session.preview_capability_version_change(
            getattr(ctx, "session", None), update_id, capability_id, capability_type,
            target_version_id, operation=operation)

    async def confirm_capability_version_change(preview_id: str, ctx: Any = None) -> dict[str, Any]:
        """Confirm the exact version change through this session's host elicitation."""
        return await release_session.confirm(getattr(ctx, "session", None), preview_id)

    for function, options in (
            (preview_capability_version_change,
             {**read_only_tool_options, "annotations": {"readOnlyHint": True,
              "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}}),
            (confirm_capability_version_change, write_tool_options)):
        function.__annotations__["ctx"] = MCPContext
        server.tool(**options)(function if inspect.iscoroutinefunction(function)
                               or function is get_maintainer_host_confirmation else off_loop(function))

    @server.tool(**write_tool_options)
    @offload_write
    def withdraw_maintainer_release(job_id: str) -> dict[str, Any]:
        """Ask the trusted host to withdraw reads from this source job and derived V2 versions; preserve content and receipts."""
        return job_library(job_id).withdraw(job_id)

    @server.tool(**read_only_tool_options)
    @off_loop
    def get_package_import_contract() -> dict[str, Any]:
        """Describe user-directed local Agent review. Read response_contract for exact record fields."""
        return {
            "contract_id":"ach.agent-review-import", "contract_version":"1.2.0",
            "server_version": __version__,
            "response_contract": review_response_contract(),
            "maintainer_library": {"contract_tool": "get_maintainer_library_contract", "stage": "C3_fixed_remote_adapter",
                                   "remote_sources_available": True, "real_remote_acceptance": "see_instance_receipt",
                                   "host_consent_adapter": maintainer_consent_handler is not None,
                                   "session_confirmation_tool": "get_maintainer_host_confirmation"},
            "maintainer_results": {"contract_tool": "get_maintainer_release_contract", "stage": "AB_experimental",
                                   "download_or_admission_available": False},
            "first_run": release_session.first_run_status(),
            "onboarding_guide": package_files("ach").joinpath("resources", "first-run.md").read_text(encoding="utf-8"),
            "instance": {"data_root": str(root.absolute()),
                         "import_state_absent": not any((root / p).exists() or (root / p).is_symlink()
                                                        for p in ("library", ".package-inbox", "staging", ".maintainer-library", ".review-choice-library")),
                         "meaning": "absence of import directories, not a provenance guarantee; use an operator-created new root"},
            "agent_instructions": package_files("ach").joinpath("resources", "agent-import.md").read_text(encoding="utf-8"),
            "attachment_review":{
                "reviewed_files":"exact hashes for every text file; no false visual-review claim for retained binaries",
                "attachment_assessments":"one item for every non-text display candidate: path, sha256, role(display_only/core_reference), state(preserved_not_used/visually_reviewed), reason",
                "core_reference":"unreviewed required reference remains a content gap",
                "scope":"only textual core is usable when display-only images remain preserved_not_used; images remain unused",
                "processing_pending":"capacity or specialized-review work, never a security verdict"},
            "recommended_start":{"profile_tool":"get_recommended_profile","prepare_tool":"prepare_recommended_library",
                "queue_tool":"get_recommended_review_queue","reviewer":"current user host Agent, no resident model service",
                "loop":"get next; read complete text and assess attachments; submit real record; continue without per-item human JSON work; report every state",
                "no_approval_shipped":True,"no_pass_quota":True},
            "semantic_reviewer":"caller_host_agent", "persists_to_local_library":True,
            "installs_or_executes_source":False, "grants_action_permissions":False,
            "requires_user_import_request":True,
            "steps":["prepare_package_import or prepare_workbuddy_library","get_package_review_request",
                     "host Agent reads all files and authors a record","submit_package_review or submit_package_reviews",
                     "search_capabilities and inspect_skill/get_expert_playbook in any later session"],
            "supported_types":["skill","expert"], "url_scope":"public fixed-commit GitHub directory",
            "host_observations": {
                "key":"condition.id", "shape":"host maps condition IDs directly to observations; no observations envelope",
                "observation":{"state":"present or missing", "evidence":"nonempty truthful current observation string"},
                "example":{"provided-task-input":{"state":"present","evidence":"The user supplied the task text in this session."}},
                "binding":"condition IDs come from the current read/review; host is runtime input, not part of the semantic record",
                "unknown":"omit unobserved conditions; unknown/invalid/missing evidence stays unverified",
                "semantics":"caller evidence only, never a host capability or permission grant"},
            "action_permission_observations": {
                "key":"execution_conditions.action", "observation":{"state":"granted or denied",
                "asset_digest":"exact current package digest", "action":"same declared action key",
                "scope":"specific authorized scope", "evidence":"actual current human authorization or denial"},
                "semantics":"omit without actual authorization; caller evidence never executes or grants permission"},
            "review_record_field_types":{"execution_conditions.requires":"nonempty string",
                "list_item_required_fields":"all named descriptive fields are nonempty strings except evidence (list of evidence objects)",
                "top_level_lists":"all eight issue/condition lists are lists, including when empty"},
            "record_trust":"explicit local caller input, never a source package approval",
            "entry_scope":"guidance under existing host permissions; raw attachments remain text",
            "conflicts":"same content is idempotent; different content never overwrites existing library entries",
            "updating_sources":"not implemented; no schedules or automatic source refresh",
        }

    @server.tool(**read_only_tool_options)
    @off_loop
    def get_recommended_profile() -> dict[str, Any]:
        """Return fixed-source everyday task selection metadata, never a preapproval."""
        return recommended_profile()

    @server.tool(**{**read_only_tool_options, "annotations": {
        "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}})
    @off_loop
    def list_source_packages(capability_type: str = "skill", offset: int = 0, limit: int = 50) -> dict[str, Any]:
        """只列上游固定版本目录。not_downloaded 仅指本次未下载正文。本机受管库请查 get_maintainer_library_status。"""
        source = recommended_profile()["source"]
        plural = {"skill": "skills", "expert": "experts"}.get(capability_type, "invalid")
        url = source["repository"] + "/tree/" + source["commit"] + "/" + plural
        return list_github_packages(url, capability_type=capability_type, offset=offset, limit=limit)

    @server.tool(**write_tool_options)
    @offload_write
    def prepare_recommended_library(source_directory: str) -> dict[str, Any]:
        """Prepare only the declared task profile from a complete selected snapshot; no model call."""
        return RecommendedStart(root).prepare(source_directory)

    @server.tool(**read_only_tool_options)
    @off_loop
    def get_recommended_review_queue(run_id: str, limit: int = 1) -> dict[str, Any]:
        """Resume current semantic-review work and expose all gaps without approving them."""
        return RecommendedStart(root).queue(run_id,limit)

    @server.tool(**{**write_tool_options, **_import_world_options()})
    @offload_write
    def prepare_package_import(
        source: str, capability_type: str = "skill", capability_id: str | None = None,
    ) -> dict[str, Any]:
        """Stage a user-selected local package or pinned GitHub directory for host-Agent review."""
        controller = ReviewedLibrary(root)
        if source.startswith(("https://","http://")):
            return controller.prepare_url(source,capability_type,capability_id)
        return controller.prepare(Path(source),capability_type,capability_id)

    @server.tool(**write_tool_options)
    @offload_write
    def prepare_workbuddy_library(source_directory: str, source_commit: str = "", source_url: str = "") -> dict[str, Any]:
        """Stage a selected local WorkBuddy snapshot via the same per-package review entry."""
        return ReviewedLibrary(root).prepare_workbuddy(Path(source_directory),source_identity={
            "kind":"caller_selected_workbuddy_snapshot","locator":source_url or source_directory,
            "commit":source_commit,"provenance_status":"caller_supplied; local content independently hashed"})

    @server.tool(**read_only_tool_options)
    @off_loop
    def get_package_review_request(import_id: str) -> dict[str, Any]:
        """Read response_contract first, then the complete untrusted package and bound review standard."""
        return ReviewedLibrary(root).request(import_id)

    @server.tool(**write_tool_options)
    @offload_write
    def submit_package_review(
        import_id: str, record: dict[str, Any], host: dict[str, Any] | None = None,
        action_permissions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Submit one bound review and persist passing guidance. Follow get_package_review_request's
        response_contract. Each facet needs reason and a nonempty evidence list, even for a single citation.
        Use a list of strings for limitations.
        """
        return ReviewedLibrary(root).submit(import_id,record,host=host,action_permissions=action_permissions)

    @server.tool(**write_tool_options)
    @offload_write
    def submit_package_reviews(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Submit one or a few host-Agent records independently; no model service or implicit approvals."""
        return ReviewedLibrary(root).submit_many(records)

    @server.tool(**read_only_tool_options)
    @off_loop
    def read_reviewed_capability(
        capability_id: str, capability_type: str, host: dict[str, Any] | None = None,
        action_permissions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read a persisted reviewed capability with complete attachments and fresh caller observations."""
        return ReviewedLibrary(root).read(capability_id,capability_type,host=host,action_permissions=action_permissions)

    @server.tool(**write_tool_options)
    @offload_write
    def report_usage(
        capability_id: str,
        capability_type: str,
        usage_mode: str,
        outcome: str,
        agent: str | None = None,
        assessment: str = "not_rated",
        artifact_verification: str = "unknown",
        blocker: str = "none",
        evidence_ref: str | None = None,
        event_id: str | None = None,
        read_binding: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Explicit structured feedback; execution requires actual use in a natural task.

        Search/resolve/read alone are not execution. Deliberate tests use pilot;
        static review uses inspection. Return managed read_binding unchanged.
        Verification is caller reported; never send raw task/output/notes/secrets.
        """
        try:
            return record_usage_report(
                root,
                capability_id=capability_id,
                capability_type=capability_type,
                agent=agent,
                usage_mode=usage_mode,
                outcome=outcome,
                assessment=assessment,
                artifact_verification=artifact_verification,
                blocker=blocker,
                evidence_ref=evidence_ref,
                event_id=event_id,
                read_binding=read_binding,
            )
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "status": "rejected",
                "changed": False,
                "event_id": event_id,
                "reason": str(exc),
                "privacy": {
                    "stored_raw_task": False,
                    "stored_raw_output": False,
                    "stored_free_text_notes": False,
                },
            }

    @server.tool(**write_tool_options)
    @offload_write
    def promote_capability(
        capability_id: str,
        capability_type: str,
        target_status: str,
        reason: str,
        evidence_refs: list[str],
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Apply one explicit audited catalog promotion; never changes trust or installs assets."""
        try:
            return apply_catalog_promotion(
                root,
                capability_id=capability_id,
                capability_type=capability_type,
                target_status=target_status,
                reason=reason,
                evidence_refs=evidence_refs,
                confirm=confirm,
                decision_source="mcp",
            )
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "status": "rejected",
                "changed": False,
                "capability": {"id": capability_id, "type": capability_type},
                "reason": str(exc),
            }

    @server.tool(**write_tool_options)
    @offload_write
    def promote_prompt_only_cohort(
        cohort_id: str,
        members: list[dict[str, str]],
        reason: str,
        evidence_refs: list[str],
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Enable a confirmed body-only prompt cohort with per-item audit records."""
        try:
            return apply_prompt_only_cohort(
                root,
                cohort_id=cohort_id,
                members=members,
                reason=reason,
                evidence_refs=evidence_refs,
                confirm=confirm,
                decision_source="mcp",
            )
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "status": "rejected",
                "changed": False,
                "cohort_id": cohort_id,
                "reason": str(exc),
            }

    @server.tool(**write_tool_options)
    @offload_write
    def withdraw_capability(
        capability_id: str,
        capability_type: str,
        target_status: str,
        reason: str,
        evidence_refs: list[str],
        confirm: bool = False,
    ) -> dict[str, Any]:
        """Move an active capability to suspended or deprecated with audit evidence."""
        try:
            return apply_catalog_withdrawal(
                root,
                capability_id=capability_id,
                capability_type=capability_type,
                target_status=target_status,
                reason=reason,
                evidence_refs=evidence_refs,
                confirm=confirm,
                decision_source="mcp",
            )
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "status": "rejected",
                "changed": False,
                "capability": {"id": capability_id, "type": capability_type},
                "reason": str(exc),
            }

    @server.tool(**write_tool_options)
    @offload_write
    def install_skill(skill_id: str, agent: str, confirm: bool = False) -> dict[str, Any]:
        """Install one reviewed Skill only after explicit confirmation."""

        try:
            managed = managed_card(skill_id, "skill")
        except (OSError, ValueError):
            managed = None
        if managed is not None and managed.get("trust_basis") == "user_selected_review_catalog_not_certification":
            return {"ok": False, "status": "explicit_complete_package_export_required", "changed": False,
                    "skill_id": skill_id, "agent": agent, "execution_authorized": False,
                    "manifest_digest": managed["manifest_digest"], "export_tool": "preview_maintainer_release",
                    "required_arguments": {"operation": "export", "scope": "selected", "selected_ids": ["skills/" + skill_id],
                                           "destination": "explicit canonical directory chosen by user"},
                    "reason": "Complete package export requires a destination-bound host confirmation; it does not register a host or execute code."}
        if managed is not None:
            return {"ok": False, "status": "mcp_available_native_install_unsupported", "changed": False,
                    "skill_id": skill_id, "agent": agent, "mcp_read_available": True,
                    "execution_authorized": False, "read_tool": "inspect_skill",
                    "reason": "This release item is available as scoped MCP guidance. Native installation/export is not supported; no complete retained package is exported."}
        normalized = agent.strip().lower()
        runtime = runtime_agent(normalized)
        adapter = get_agent_adapter(
            normalized,
            home=codex_home if runtime == "codex" else None,
            hermes_skills_root=hermes_skills_root if runtime == "hermes" else None,
        )
        if not confirm:
            return {
                "ok": False,
                "agent": normalized,
                "skill_id": skill_id,
                "status": "confirmation_required",
                "confirmed": False,
                "changed": False,
                "result": None,
                "reason": "installation requires explicit confirm=true",
            }
        try:
            result = adapter.install(root, skill_id, confirmed=True)
        except InstallError as exc:
            return {
                "ok": False,
                "agent": normalized,
                "skill_id": skill_id,
                "status": "rejected",
                "confirmed": True,
                "changed": False,
                "result": None,
                "reason": str(exc),
            }
        return {
            "ok": True,
            "agent": normalized,
            "skill_id": skill_id,
            "status": "installed",
            "confirmed": True,
            "changed": True,
            "result": result,
            "reason": None,
        }

    return server



def run_server(
    root: Path,
    transport: str = "stdio",
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    path: str = "/mcp",
    codex_home: Path | None = None,
    hermes_skills_root: Path | None = None,
    maintainer_release_paths=(),
    review_package_limits=None,
) -> None:
    """Run the MCP server with explicit local HTTP configuration.

    The HTTP transport is intentionally bound to localhost by default. A
    caller must opt into a different bind address and is responsible for
    authentication and network exposure outside this process.
    """

    if transport not in {"stdio", "streamable-http"}:
        raise ValueError(f"unsupported MCP transport: {transport}")
    if not 1 <= port <= 65535:
        raise ValueError(f"MCP port must be between 1 and 65535: {port}")
    normalized_path = path.strip()
    if not normalized_path:
        raise ValueError("MCP streamable HTTP path must not be empty")
    if not normalized_path.startswith("/"):
        normalized_path = f"/{normalized_path}"

    server = create_server(
        root,
        codex_home=codex_home,
        hermes_skills_root=hermes_skills_root,
        maintainer_release_paths=maintainer_release_paths,
        **({"review_package_limits": review_package_limits} if review_package_limits else {}),
    )
    if transport == "stdio":
        server.run(transport=transport)
        return
    # SDK 1.x reads HTTP options from settings; SDK 2.x accepts run kwargs.
    if not any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in inspect.signature(server.run).parameters.values()
    ):
        server.settings.host = host
        server.settings.port = port
        server.settings.streamable_http_path = normalized_path
        server.run(transport=transport)
        return
    server.run(
        transport=transport,
        host=host,
        port=port,
        streamable_http_path=normalized_path,
    )
