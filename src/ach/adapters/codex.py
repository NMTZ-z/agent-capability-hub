from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from ..installer import INSTALL_RECORD, InstallError, _validate_component, install_skill, uninstall_skill


class LocalSkillAgentAdapter:
    """Common safe filesystem behavior for local Agent Skill directories.

    Subclasses only define the Agent identity and its conventional home
    directory. Inspection is read-only; writes remain explicit and reuse the
    reviewed-asset installer.
    """

    agent_id = ""
    display_name = "Agent"
    agent_dir_name = ""

    def __init__(self, home: Path | None = None, skills_root: Path | None = None) -> None:
        self.home = _absolute_path(home or Path.home())
        self._skills_root_override = (
            _absolute_path(skills_root) if skills_root is not None else None
        )

    @property
    def agent_home_dir(self) -> Path:
        return self.home / self.agent_dir_name

    @property
    def skills_root(self) -> Path:
        return self._skills_root_override or (self.agent_home_dir / "skills")

    def inspect_target(self) -> dict[str, Any]:
        """Return a read-only readiness report for the Agent Skill target."""

        agent_home_dir = self.agent_home_dir
        skills_root = self.skills_root
        agent_home_is_symlink = agent_home_dir.is_symlink()
        skills_root_is_symlink = skills_root.is_symlink()
        skills_root_exists = skills_root.exists() or skills_root_is_symlink
        skills_root_is_directory = skills_root.is_dir() if skills_root_exists else False

        reason: str | None = None
        if not self.home.is_dir() or self.home.is_symlink():
            reason = f"{self.display_name} home is missing or symlinked: {self.home}"
        elif self._skills_root_override is None and agent_home_is_symlink:
            reason = f"{self.display_name} directory is symlinked: {agent_home_dir}"
        elif (
            self._skills_root_override is None
            and agent_home_dir.exists()
            and not agent_home_dir.is_dir()
        ):
            reason = f"{self.display_name} directory is not a directory: {agent_home_dir}"
        elif _symlinked_parent(skills_root):
            reason = f"{self.display_name} Skill path has a symlinked parent: {skills_root}"
        elif skills_root_is_symlink:
            reason = f"{self.display_name} Skill directory is symlinked: {skills_root}"
        elif skills_root_exists and not skills_root_is_directory:
            reason = f"{self.display_name} Skill path is not a directory: {skills_root}"

        if skills_root_is_directory:
            creation_parent = skills_root
            writable: bool | None = os.access(skills_root, os.W_OK)
        elif skills_root.parent.is_dir() and not skills_root.parent.is_symlink():
            creation_parent = skills_root.parent
            writable = None
        elif agent_home_dir.is_dir() and not agent_home_is_symlink:
            creation_parent = agent_home_dir
            writable = None
        else:
            creation_parent = _nearest_existing_parent(skills_root)
            writable = None

        parent_writable = creation_parent.is_dir() and os.access(creation_parent, os.W_OK)
        can_create = reason is None and parent_writable
        ready = reason is None and (
            bool(writable) if skills_root_is_directory else can_create
        )
        if reason is None and not ready:
            reason = f"{self.display_name} Skill target is not writable: {skills_root}"

        return {
            "agent": self.agent_id,
            "home": str(self.home),
            "agent_home_dir": str(agent_home_dir),
            "agent_home_exists": agent_home_dir.exists() or agent_home_is_symlink,
            "agent_home_is_symlink": agent_home_is_symlink,
            "skills_root": str(skills_root),
            "skills_root_override": self._skills_root_override is not None,
            f"{self.agent_id}_dir": str(agent_home_dir),
            f"{self.agent_id}_dir_exists": agent_home_dir.exists() or agent_home_is_symlink,
            f"{self.agent_id}_dir_is_symlink": agent_home_is_symlink,
            "skills_root_exists": skills_root_exists,
            "skills_root_is_directory": skills_root_is_directory,
            "skills_root_is_symlink": skills_root_is_symlink,
            "writable": writable,
            "creation_parent": str(creation_parent),
            "creation_parent_writable": parent_writable,
            "can_create": can_create,
            "ready": ready,
            "reason": reason,
        }

    def inspect_skill(self, skill_id: str) -> dict[str, Any]:
        """Report whether one target Skill is safely present and ACH-managed."""

        try:
            _validate_component(skill_id, "skill id")
        except InstallError as exc:
            return {
                "id": skill_id,
                "target_path": None,
                "exists": False,
                "is_directory": False,
                "is_symlink": False,
                "managed": False,
                "installed": False,
                "status": "invalid_id",
                "reason": str(exc),
            }

        target = self.skills_root / skill_id
        target_status = self.inspect_target()
        root_is_safe = target_status["skills_root_is_directory"] or (
            not target_status["skills_root_exists"] and target_status["can_create"]
        )
        base = {
            "id": skill_id,
            "target_path": str(target),
            "exists": False,
            "is_directory": False,
            "is_symlink": False,
            "managed": False,
            "installed": False,
        }
        if not root_is_safe:
            return {
                **base,
                "status": "target_unavailable",
                "reason": target_status["reason"]
                or f"{self.display_name} Skill target is unavailable: {self.skills_root}",
            }

        is_symlink = target.is_symlink()
        exists = target.exists() or is_symlink
        is_directory = target.is_dir() and not is_symlink
        result = {
            **base,
            "exists": exists,
            "is_directory": is_directory,
            "is_symlink": is_symlink,
        }
        if is_symlink:
            return {
                **result,
                "status": "symlink",
                "reason": f"refusing to inspect symlinked Skill target: {target}",
            }
        if not exists:
            return {**result, "status": "missing", "reason": None}
        if not is_directory:
            return {
                **result,
                "status": "not_directory",
                "reason": f"Skill target is not a directory: {target}",
            }

        marker = target / INSTALL_RECORD
        if marker.is_symlink():
            return {
                **result,
                "status": "invalid_record",
                "reason": f"ACH install record is symlinked: {marker}",
            }
        if not marker.exists():
            return {
                **result,
                "status": "present_unmanaged",
                "reason": f"Skill directory has no valid ACH install record: {target}",
            }
        if not marker.is_file():
            return {
                **result,
                "status": "invalid_record",
                "reason": f"ACH install record is not a regular file: {marker}",
            }
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return {
                **result,
                "status": "invalid_record",
                "reason": f"invalid ACH install record: {marker} ({exc})",
            }
        managed = (
            isinstance(record, dict)
            and record.get("manager") == "ach"
            and record.get("schema_version") == 1
            and record.get("type") == "skill"
            and record.get("id") == skill_id
            and record.get("agent") == self.agent_id
        )
        if not managed:
            return {
                **result,
                "status": "invalid_record",
                "reason": f"ACH install record does not match {self.agent_id}/{skill_id}: {marker}",
            }
        return {
            **result,
            "managed": True,
            "installed": True,
            "status": "installed",
            "reason": None,
        }

    def install(self, root: Path, skill_id: str, *, confirmed: bool = False) -> dict[str, str]:
        """Install a reviewed Skill into the Agent after explicit confirmation."""

        _require_confirmation(confirmed, self.display_name, self.skills_root)
        self._require_safe_target(for_install=True)
        return install_skill(root, skill_id, self.skills_root, agent=self.agent_id)

    def uninstall(self, skill_id: str, *, confirmed: bool = False) -> dict[str, Any]:
        """Uninstall only an ACH-managed Skill after explicit confirmation."""

        _require_confirmation(confirmed, self.display_name, self.skills_root)
        self._require_safe_target(for_install=False)
        return uninstall_skill(self.skills_root, skill_id)

    def _require_safe_target(self, *, for_install: bool) -> None:
        report = self.inspect_target()
        if not report["ready"]:
            raise InstallError(
                report["reason"]
                or f"{self.display_name} Skill target is not ready: {self.skills_root}"
            )
        if not for_install and not report["skills_root_is_directory"]:
            raise InstallError(f"{self.display_name} Skill directory does not exist: {self.skills_root}")


class CodexAgentAdapter(LocalSkillAgentAdapter):
    """Map ACH Skills to Codex's conventional local Skill directory."""

    agent_id = "codex"
    display_name = "Codex"
    agent_dir_name = ".codex"

    @property
    def codex_dir(self) -> Path:
        """Compatibility alias retained for callers of the original adapter."""

        return self.agent_home_dir


def _require_confirmation(confirmed: bool, display_name: str, skills_root: Path) -> None:
    if not confirmed:
        raise InstallError(
            f"{display_name} adapter requires explicit confirmation before changing {skills_root}; "
            "pass --confirm"
        )


def _symlinked_parent(path: Path) -> Path | None:
    """Return a directly relevant symlinked path component, if any.

    Do not walk all absolute ancestors: on macOS ``/var`` commonly aliases
    ``/private/var`` and is unrelated to the Agent-owned target.
    """

    for candidate in (path, path.parent, _nearest_existing_parent(path)):
        if candidate.is_symlink():
            return candidate
    return None


def _nearest_existing_parent(path: Path) -> Path:
    candidate = path.parent
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate


def _absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))
