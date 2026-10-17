from __future__ import annotations

from typing import Any

from ..installer import InstallError


class ReadOnlyMCPAgentAdapter:
    """Represent an Agent that consumes ACH through read-only MCP.

    This adapter deliberately has no filesystem target. It makes generic MCP
    consumption discoverable for Lingxi and future Agent runtimes while
    keeping native Skill installation explicit and platform-specific.
    """

    agent_id = "generic_mcp"
    display_name = "Generic MCP client"

    def __init__(self, identity: str) -> None:
        self.identity = identity

    def inspect_target(self) -> dict[str, Any]:
        return {
            "agent": self.identity,
            "runtime": self.agent_id,
            "transport": "mcp",
            "mode": "read_only",
            "supported": True,
            "ready": True,
            "identity_source": "caller_supplied",
            "identity_verified": False,
            "profile_registration_checked": False,
            "host_runtime_checked": False,
            "guidance": (
                "supported/ready describe read-only MCP adapter availability only. "
                "identity/profile echo caller input; no profile registration or host execution was checked."
            ),
            "writable": False,
            "install_supported": False,
            "reason": None,
        }

    def inspect_skill(self, skill_id: str) -> dict[str, Any]:
        return {
            "id": skill_id,
            "target_path": None,
            "exists": False,
            "is_directory": False,
            "is_symlink": False,
            "managed": False,
            "installed": False,
            "status": "available_via_read_only_mcp",
            "reason": None,
        }

    def install(self, root: Any, skill_id: str, *, confirmed: bool = False) -> dict[str, str]:
        raise InstallError(
            f"{self.identity} uses read-only MCP access; native Skill installation is not available"
        )

    def uninstall(self, skill_id: str, *, confirmed: bool = False) -> dict[str, Any]:
        raise InstallError(
            f"{self.identity} uses read-only MCP access; native Skill uninstall is not available"
        )
