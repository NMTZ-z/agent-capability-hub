"""Stable Agent identity aliases and runtime-family resolution."""

from __future__ import annotations


CODEX = "codex"
HERMES = "hermes"
GENERIC_MCP = "generic_mcp"

# Agent Home members that run on Hermes profiles.  The profile is an identity
# label, not a new filesystem platform or a second Skill installation root.
HERMES_PROFILES = frozenset(
    {
        "sisi",
        "lili",
        "susu",
        "xixi",
        "yaoyao",
        "vivi",
        "dayingtao",
    }
)


def normalize_agent(agent: str) -> str:
    if not isinstance(agent, str) or not agent.strip():
        raise ValueError("agent must be a non-empty string")
    return agent.strip().lower()


def runtime_agent(agent: str) -> str:
    """Return the compatibility/runtime family for an Agent identity."""

    normalized = normalize_agent(agent)
    if normalized == CODEX:
        return CODEX
    if normalized == HERMES or normalized in HERMES_PROFILES:
        return HERMES
    # Unknown runtimes can consume ACH through read-only MCP, but do not get
    # a guessed local Skill directory or installation target.
    return GENERIC_MCP
