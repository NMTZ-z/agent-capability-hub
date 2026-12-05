"""Stable Agent identity aliases and runtime-family resolution."""

from __future__ import annotations

import re


CODEX = "codex"
HERMES = "hermes"
GENERIC_MCP = "generic_mcp"

# Named profiles declare their runtime instead of relying on private aliases.
_HERMES_PROFILE = re.compile(r"hermes:[a-z0-9][a-z0-9_-]*")


def normalize_agent(agent: str) -> str:
    if not isinstance(agent, str) or not agent.strip():
        raise ValueError("agent must be a non-empty string")
    return agent.strip().lower()


def runtime_agent(agent: str) -> str:
    """Return the compatibility/runtime family for an Agent identity."""

    normalized = normalize_agent(agent)
    if normalized == CODEX:
        return CODEX
    if normalized == HERMES or _HERMES_PROFILE.fullmatch(normalized):
        return HERMES
    # Unknown runtimes can consume ACH through read-only MCP, but do not get
    # a guessed local Skill directory or installation target.
    return GENERIC_MCP
