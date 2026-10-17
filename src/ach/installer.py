from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .agent_identity import GENERIC_MCP, runtime_agent
from .registry.indexer import index_library
from .registry.models import Capability


INSTALL_RECORD = ".ach-install.json"
INSTALLABLE_TRUST_LEVELS = {"reviewed", "trusted"}
_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class InstallError(ValueError):
    """Raised when a Skill cannot be installed or safely removed."""


@dataclass(frozen=True)
class InstallResult:
    id: str
    type: str
    agent: str
    version: str
    trust_level: str
    source_asset: str
    destination: str

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id,
            "type": self.type,
            "agent": self.agent,
            "version": self.version,
            "trust_level": self.trust_level,
            "source_asset": self.source_asset,
            "destination": self.destination,
        }


def install_skill(root: Path, skill_id: str, destination_root: Path, *, agent: str = "generic") -> dict[str, str]:
    """Install one reviewed formal Skill into an Agent-owned directory.

    Installation is an explicit file copy only. It never executes a payload,
    installs dependencies, follows symlinks, or overwrites an existing target.
    """

    _validate_component(skill_id, "skill id")
    _validate_component(agent, "agent")
    root = root.resolve()
    destination_root = _prepare_destination_root(destination_root)
    capability = _find_formal_skill(root, skill_id)
    _check_installable(capability, agent)
    source_dir = _formal_asset_dir(root, capability)
    if (source_dir / INSTALL_RECORD).exists() or (source_dir / INSTALL_RECORD).is_symlink():
        raise InstallError(f"formal Skill contains reserved file {INSTALL_RECORD}: {source_dir}")

    target = destination_root / skill_id
    if target.is_symlink() or target.exists():
        raise InstallError(f"installation target already exists and will not be overwritten: {target}")

    record = {
        "manager": "ach",
        "schema_version": 1,
        "id": capability.id,
        "type": capability.type,
        "agent": agent,
        "version": capability.version,
        "trust_level": capability.trust_level,
        "source": capability.source,
        "source_id": capability.source_id,
        "installed_at": datetime.now(timezone.utc).isoformat(),
    }

    with tempfile.TemporaryDirectory(prefix=f".{skill_id}.ach-", dir=destination_root) as temp_dir:
        temporary_target = Path(temp_dir) / skill_id
        temporary_target.mkdir()
        _copy_tree_without_symlinks(source_dir, temporary_target)
        (temporary_target / INSTALL_RECORD).write_text(
            json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        os.replace(temporary_target, target)

    result = InstallResult(
        id=capability.id,
        type=capability.type,
        agent=agent,
        version=capability.version,
        trust_level=capability.trust_level,
        source_asset=capability.asset_path,
        destination=str(target),
    )
    return result.to_dict()


def uninstall_skill(destination_root: Path, skill_id: str) -> dict[str, Any]:
    """Remove a Skill only when its target carries a valid ACH install record."""

    _validate_component(skill_id, "skill id")
    destination_root = Path(destination_root).expanduser()
    target = destination_root / skill_id
    if target.is_symlink():
        raise InstallError(f"refusing to inspect symlinked installation target: {target}")
    if not target.is_dir():
        raise InstallError(f"managed installation not found: {target}")

    marker = target / INSTALL_RECORD
    if marker.is_symlink() or not marker.is_file():
        raise InstallError(f"refusing to remove unmanaged directory: {target}")
    try:
        record = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InstallError(f"invalid ACH install record: {marker}") from exc
    if not isinstance(record, dict) or record.get("manager") != "ach":
        raise InstallError(f"refusing to remove directory with an unknown install record: {target}")
    if record.get("type") != "skill" or record.get("id") != skill_id:
        raise InstallError(f"install record does not match target: {target}")

    shutil.rmtree(target)
    return {"id": skill_id, "type": "skill", "destination": str(target), "removed": True}


def _find_formal_skill(root: Path, skill_id: str) -> Capability:
    for capability in index_library(root):
        if capability.type == "skill" and capability.id == skill_id:
            return capability
    raise InstallError(f"formal reviewed Skill not found: {skill_id}")


def _check_installable(capability: Capability, agent: str) -> None:
    if capability.source_metadata.get("review_scope") == "guidance_only":
        raise InstallError("Agent-reviewed guidance admission does not authorize native installation")
    if capability.trust_level not in INSTALLABLE_TRUST_LEVELS:
        raise InstallError(
            f"Skill {capability.id!r} has trust level {capability.trust_level!r}; "
            "only reviewed or trusted formal Skills may be installed"
        )

    runtime = runtime_agent(agent)
    if runtime == GENERIC_MCP and agent not in {"generic", "generic_mcp"}:
        raise InstallError(
            f"Agent {agent!r} has read-only MCP access; native Skill installation is unavailable"
        )
    compatibility = capability.compatibility
    keys = [runtime]
    if runtime == "generic_mcp":
        keys.append("generic_mcp")
    elif agent == "generic_mcp":
        keys.append("generic")
    matching_key = next((key for key in keys if key in compatibility), None)
    if matching_key is None:
        if compatibility:
            raise InstallError(f"Skill {capability.id!r} has no compatibility declaration for agent {agent!r}")
        return
    value = compatibility[matching_key]
    if value is None:
        return
    if isinstance(value, bool) and value:
        return
    if isinstance(value, str) and value.strip().lower() in {"true", "yes", "supported", "compatible"}:
        return
    raise InstallError(f"Skill {capability.id!r} is not declared compatible with agent {agent!r}")


def _formal_asset_dir(root: Path, capability: Capability) -> Path:
    library_root = (root / "library").resolve()
    source_dir = root / capability.asset_path
    if source_dir.is_symlink() or not source_dir.is_dir():
        raise InstallError(f"formal Skill directory is missing or symlinked: {source_dir}")
    resolved = source_dir.resolve()
    try:
        resolved.relative_to(library_root)
    except ValueError as exc:
        raise InstallError(f"formal Skill is outside the library: {source_dir}") from exc
    return source_dir


def _prepare_destination_root(path: Path) -> Path:
    destination = Path(path).expanduser()
    if destination.is_symlink():
        raise InstallError(f"refusing to use symlinked destination root: {destination}")
    if destination.exists() and not destination.is_dir():
        raise InstallError(f"destination root is not a directory: {destination}")
    destination.mkdir(parents=True, exist_ok=True)
    return destination


def _copy_tree_without_symlinks(source: Path, destination: Path) -> None:
    for current, directories, files in os.walk(source, topdown=True, followlinks=False):
        current_path = Path(current)
        relative = current_path.relative_to(source)
        destination_dir = destination / relative
        destination_dir.mkdir(parents=True, exist_ok=True)

        directories.sort()
        for directory in directories:
            source_path = current_path / directory
            if source_path.is_symlink():
                raise InstallError(f"refusing to copy symlinked directory: {source_path}")
            (destination_dir / directory).mkdir()

        files.sort()
        for filename in files:
            source_path = current_path / filename
            if source_path.is_symlink() or not source_path.is_file():
                raise InstallError(f"refusing to copy symlinked or non-regular file: {source_path}")
            relative_file = source_path.relative_to(source)
            if relative_file.as_posix() == INSTALL_RECORD:
                raise InstallError(f"formal Skill contains reserved file {INSTALL_RECORD}: {source_path}")
            target_path = destination / relative_file
            target_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_path, target_path)


def _validate_component(value: str, label: str) -> None:
    if not value or not _SAFE_COMPONENT.fullmatch(value):
        raise InstallError(f"invalid {label}: {value!r}")
