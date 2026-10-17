from __future__ import annotations

from pathlib import Path
from typing import Any

from .adapters import inspect_agent_skills, inspect_agent_status
from .registry.indexer import index_repository
from .resolver import resolve_task as resolve_capability_plan


def resolve_task_response(
    root: Path,
    task_text: str,
    agent: str | None = None,
    *,
    include_pilot: bool = False,
    codex_home: Path | None = None,
    hermes_skills_root: Path | None = None,
) -> dict[str, Any]:
    """Build the shared CLI/MCP response around the filesystem-free plan core.

    The Resolver remains responsible only for deterministic capability
    matching. Agent readiness is an outer adapter concern and is therefore
    added here without changing the filesystem-free selection rules or their
    shared CLI/MCP contract.
    """

    plan = resolve_capability_plan(
        task_text,
        index_repository(root),
        agent=agent,
        include_pilot=include_pilot,
    )
    response = plan.to_dict()
    response["agent_status"] = (
        inspect_agent_status(
            plan.agent,
            home=codex_home,
            hermes_skills_root=hermes_skills_root,
        )
        if plan.agent is not None
        else None
    )
    selected_skill_ids = [item.id for item in plan.selected if item.type == "skill"]
    response["selected_skill_status"] = (
        inspect_agent_skills(
            plan.agent,
            selected_skill_ids,
            home=codex_home,
            hermes_skills_root=hermes_skills_root,
        )
        if plan.agent is not None
        else None
    )
    return response
