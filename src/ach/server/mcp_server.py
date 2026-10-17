from __future__ import annotations

import inspect
from importlib.resources import files as package_files
from pathlib import Path
from typing import Any

from .. import __version__
from ..adapters import get_agent_adapter, inspect_agent_status
from ..agent_identity import runtime_agent
from ..feedback import capability_read_metadata, read_usage_metrics, record_usage_report
from ..governance import (
    promote_capability as apply_catalog_promotion,
    promote_prompt_only_cohort as apply_prompt_only_cohort,
    withdraw_capability as apply_catalog_withdrawal,
)
from ..installer import InstallError
from ..planning import resolve_task_response
from ..registry.indexer import index_repository
from ..registry.store import CapabilityStore
from ..reviewed_library import ReviewedLibrary
from ..recommended import RecommendedStart, recommended_profile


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
        "contract_version": "1.2.0",
        "server_version": __version__,
        "mcp": {
            "protocol_version": "negotiated_during_initialize",
            "transports": ["stdio", "streamable-http"],
            "supported_sdk_major_versions": [1, 2],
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
            "inspect_agent",
            "resolve_task",
        ],
        "other_read_tools": ["get_usage_metrics", "get_package_import_contract", "get_package_review_request", "read_reviewed_capability", "get_recommended_profile", "get_recommended_review_queue"],
        "read_semantics": {
            "reads_change_usage_or_catalog_state": False,
            "get_capability_card_returns_body": False,
            "search_and_typed_reads_may_return_body": True,
            "resolve_task_executes_or_installs": False,
            "startup_rebuilds_derived_registry_cache": True,
            "source_of_truth": "library_files",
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
            ],
        },
        "recovery": {
            "client_owns_session": True,
            "ach_persists_or_resumes_client_session": False,
            "resume_policy": "exact_session_id_only",
            "steps": ["reconnect", "initialize", "tools_list", "repeat_required_read"],
        },
        "versioning": {
            "major": "breaking tool, identity, authentication, or error semantics",
            "minor": "additive tools or fields",
            "patch": "clarification without behavior change",
            "unknown_major_policy": "fail_closed",
        },
    }


def create_server(
    root: Path,
    *,
    codex_home: Path | None = None,
    hermes_skills_root: Path | None = None,
) -> Any:
    """Create the optional MCP server without importing MCP at Registry import time."""

    try:
        from mcp.server.fastmcp import FastMCP
    except ImportError as exc:
        try:
            from mcp.server import MCPServer
        except ImportError:
            raise RuntimeError("MCP support is optional; install agent-capability-hub[mcp] first") from exc

        # MCP 2.x renamed FastMCP to MCPServer and removed the json_response
        # constructor option. The tool registration surface is otherwise the
        # same for this adapter, so keep one implementation path.
        server = MCPServer(
            name="Agent Capability Hub",
            description="Registry, deterministic planner, and explicit confirmed installer.",
            version=__version__,
        )
    else:
        server = FastMCP("Agent Capability Hub", json_response=True)
        # SDK 1.x exposes the protocol version on its low-level Server, not
        # the FastMCP constructor. Keep this compatibility seam here.
        server._mcp_server.version = __version__

    read_only_tool_options = _read_only_tool_options()
    write_tool_options = _write_tool_options()

    @server.tool(**read_only_tool_options)
    def get_capability_read_contract() -> dict[str, Any]:
        """Describe the versioned, read-only ACH capability interface."""
        return _capability_read_contract()

    database_path = root / "registry" / "capabilities.db"
    with CapabilityStore(database_path) as store:
        # Rebuilding at server creation also repairs a database created by an
        # older schema version; the file-backed catalog remains authoritative.
        store.rebuild(index_repository(root))

    @server.tool(**read_only_tool_options)
    def search_capabilities(
        query: str,
        types: list[str] | None = None,
        domains: list[str] | None = None,
        statuses: list[str] | None = None,
        readiness: list[str] | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Search indexed capabilities; catalog visibility is not execution approval."""
        with CapabilityStore(root / "registry" / "capabilities.db") as store:
            return [
                item.to_dict()
                for item in store.search(
                    query,
                    types=types,
                    limit=limit,
                    domains=domains,
                    statuses=statuses,
                    readiness=readiness,
                )
            ]

    @server.tool(**read_only_tool_options)
    def get_capability_card(
        capability_id: str, capability_type: str | None = None, agent: str | None = None,
    ) -> dict[str, Any]:
        """Return a body-free catalog card without implying trust or executability."""
        with CapabilityStore(root / "registry" / "capabilities.db") as store:
            result = store.get(capability_id, capability_type)
        if result is None:
            raise ValueError(f"capability not found: {capability_id}")
        return {**result.to_catalog_dict(), **capability_read_metadata(result, agent)}

    @server.tool(**read_only_tool_options)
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
    def get_workflow(workflow_id: str, agent: str | None = None) -> dict[str, Any]:
        """Return a complete Workflow body and its metadata."""
        return _get_typed(root, workflow_id, "workflow", agent)

    @server.tool(**read_only_tool_options)
    def get_expert_playbook(expert_id: str, agent: str | None = None) -> dict[str, Any]:
        """Return an Expert Playbook without changing the calling Agent's persona."""
        return _get_typed(root, expert_id, "expert", agent)

    @server.tool(**read_only_tool_options)
    def inspect_skill(skill_id: str, agent: str | None = None) -> dict[str, Any]:
        """Return Skill source, permissions, compatibility, trust, and body metadata."""
        return _get_typed(root, skill_id, "skill", agent)

    @server.tool(**read_only_tool_options)
    def inspect_agent(agent: str) -> dict[str, Any]:
        """Read the registered Agent Adapter status without changing the filesystem."""
        return inspect_agent_status(
            agent,
            home=codex_home,
            hermes_skills_root=hermes_skills_root,
        )

    @server.tool(**read_only_tool_options)
    def resolve_task(
        task_text: str,
        agent: str | None = None,
        include_pilot: bool = False,
    ) -> dict[str, Any]:
        """Build a deterministic plan; pilot assets require explicit opt-in."""
        return resolve_task_response(
            root,
            task_text,
            agent=agent,
            include_pilot=include_pilot,
            codex_home=codex_home,
            hermes_skills_root=hermes_skills_root,
        )


    @server.tool(**read_only_tool_options)
    def get_package_import_contract() -> dict[str, Any]:
        """Describe user-directed local Agent review and persistent guidance admission."""
        return {
            "contract_id":"ach.agent-review-import", "contract_version":"1.1.0",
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
    def get_recommended_profile() -> dict[str, Any]:
        """Return fixed-source everyday task selection metadata, never a preapproval."""
        return recommended_profile()

    @server.tool(**write_tool_options)
    def prepare_recommended_library(source_directory: str) -> dict[str, Any]:
        """Prepare only the declared task profile from a complete selected snapshot; no model call."""
        return RecommendedStart(root).prepare(source_directory)

    @server.tool(**read_only_tool_options)
    def get_recommended_review_queue(run_id: str, limit: int = 1) -> dict[str, Any]:
        """Resume current semantic-review work and expose all gaps without approving them."""
        return RecommendedStart(root).queue(run_id,limit)

    @server.tool(**{**write_tool_options, **_import_world_options()})
    def prepare_package_import(
        source: str, capability_type: str = "skill", capability_id: str | None = None,
    ) -> dict[str, Any]:
        """Stage a user-selected local package or pinned GitHub directory for host-Agent review."""
        controller = ReviewedLibrary(root)
        if source.startswith(("https://","http://")):
            return controller.prepare_url(source,capability_type,capability_id)
        return controller.prepare(Path(source),capability_type,capability_id)

    @server.tool(**write_tool_options)
    def prepare_workbuddy_library(source_directory: str, source_commit: str = "", source_url: str = "") -> dict[str, Any]:
        """Stage a selected local WorkBuddy snapshot via the same per-package review entry."""
        return ReviewedLibrary(root).prepare_workbuddy(Path(source_directory),source_identity={
            "kind":"caller_selected_workbuddy_snapshot","locator":source_url or source_directory,
            "commit":source_commit,"provenance_status":"caller_supplied; local content independently hashed"})

    @server.tool(**read_only_tool_options)
    def get_package_review_request(import_id: str) -> dict[str, Any]:
        """Return the complete untrusted package and bound standard for review, not adoption."""
        return ReviewedLibrary(root).request(import_id)

    @server.tool(**write_tool_options)
    def submit_package_review(
        import_id: str, record: dict[str, Any], host: dict[str, Any] | None = None,
        action_permissions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Consume this host Agent's current review; automatically persist passing user-requested guidance."""
        return ReviewedLibrary(root).submit(import_id,record,host=host,action_permissions=action_permissions)

    @server.tool(**write_tool_options)
    def submit_package_reviews(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Submit one or a few host-Agent records independently; no model service or implicit approvals."""
        return ReviewedLibrary(root).submit_many(records)

    @server.tool(**read_only_tool_options)
    def read_reviewed_capability(
        capability_id: str, capability_type: str, host: dict[str, Any] | None = None,
        action_permissions: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read a persisted reviewed capability with complete attachments and fresh caller observations."""
        return ReviewedLibrary(root).read(capability_id,capability_type,host=host,action_permissions=action_permissions)

    @server.tool(**write_tool_options)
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
    ) -> dict[str, Any]:
        """Explicit structured feedback; execution requires actual use in a natural task.

        Search/resolve/read alone are not execution. Deliberate tests use pilot;
        static review uses inspection. Never send raw task/output/notes/secrets.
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
    def install_skill(skill_id: str, agent: str, confirm: bool = False) -> dict[str, Any]:
        """Install one reviewed Skill only after explicit confirmation."""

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


def _get_typed(root: Path, capability_id: str, expected_type: str, agent: str | None = None) -> dict[str, Any]:
    with CapabilityStore(root / "registry" / "capabilities.db") as store:
        result = store.get(capability_id, expected_type)
    if result is None or result.type != expected_type:
        raise ValueError(f"{expected_type} not found: {capability_id}")
    if result.source_metadata.get("admission_kind") == "agent_review_v1":
        return {**ReviewedLibrary(root).read(capability_id,expected_type), **capability_read_metadata(result,agent)}
    return {**result.to_dict(), **capability_read_metadata(result, agent)}


def run_server(
    root: Path,
    transport: str = "stdio",
    *,
    host: str = "127.0.0.1",
    port: int = 8000,
    path: str = "/mcp",
    codex_home: Path | None = None,
    hermes_skills_root: Path | None = None,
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
