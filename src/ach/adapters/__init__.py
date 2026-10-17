"""Agent-specific adapters for validated capability loading and installation."""

from pathlib import Path
from typing import Any

from ..agent_identity import GENERIC_MCP, HERMES, normalize_agent, runtime_agent
from .codex import CodexAgentAdapter
from .generic import ReadOnlyMCPAgentAdapter
from .hermes import HermesAgentAdapter


def get_agent_adapter(
    agent: str,
    *,
    home: Path | None = None,
    hermes_skills_root: Path | None = None,
) -> Any | None:
    """Return a registered adapter without guessing unsupported Agent paths."""

    normalized = normalize_agent(agent)
    runtime = runtime_agent(normalized)
    if runtime == "codex":
        return CodexAgentAdapter(home)
    if runtime == HERMES:
        return HermesAgentAdapter(home=home, skills_root=hermes_skills_root)
    return ReadOnlyMCPAgentAdapter(normalized)


def inspect_agent_status(
    agent: str,
    *,
    home: Path | None = None,
    hermes_skills_root: Path | None = None,
) -> dict[str, Any]:
    """Return the stable, read-only status envelope for one Agent."""

    normalized = normalize_agent(agent)
    runtime = runtime_agent(normalized)
    adapter = get_agent_adapter(
        normalized,
        home=home if runtime == "codex" else None,
        hermes_skills_root=hermes_skills_root if runtime == HERMES else None,
    )
    status = adapter.inspect_target()
    if normalized != runtime:
        status["profile"] = normalized
        status["runtime"] = runtime
    return {
        "agent": normalized,
        "adapter": adapter.agent_id,
        "supported": True,
        "status": status,
        "reason": None,
    }


def inspect_agent_skills(
    agent: str,
    skill_ids: list[str],
    *,
    home: Path | None = None,
    hermes_skills_root: Path | None = None,
) -> dict[str, Any]:
    """Report selected Skill availability through the registered adapter."""

    normalized = normalize_agent(agent)
    runtime = runtime_agent(normalized)
    adapter = get_agent_adapter(
        normalized,
        home=home if runtime == "codex" else None,
        hermes_skills_root=hermes_skills_root if runtime == HERMES else None,
    )
    return {
        "agent": normalized,
        "adapter": adapter.agent_id,
        "supported": True,
        "items": [adapter.inspect_skill(skill_id) for skill_id in skill_ids],
        "reason": None,
    }
