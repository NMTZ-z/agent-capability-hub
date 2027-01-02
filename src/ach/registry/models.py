from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class Capability:
    """A normalized capability asset loaded from a manifest and body file."""

    id: str
    type: str
    name: str
    description: str = ""
    body: str = ""
    body_path: str = ""
    asset_path: str = ""
    tags: list[str] = field(default_factory=list)
    domains: list[str] = field(default_factory=list)
    functions: list[str] = field(default_factory=list)
    source: str = "local"
    source_id: str = ""
    trust_level: str = "unreviewed"
    version: str = "0.1.0"
    permissions: dict[str, Any] = field(default_factory=dict)
    compatibility: dict[str, Any] = field(default_factory=dict)
    dependencies: list[str] = field(default_factory=list)
    catalog_status: str = "enabled"
    readiness: str = "unknown"
    execution_mode: str = "unknown"
    risk_flags: list[str] = field(default_factory=list)
    catalog_origin: str = "default"
    source_metadata: dict[str, Any] = field(default_factory=dict)

    # Ephemeral index projection only. Never publish entry tokens on cards or audits.
    entry_keywords: tuple = field(default=(), kw_only=True, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result.pop("entry_keywords")
        return result

    def to_catalog_dict(self) -> dict[str, Any]:
        """Return a body-free, searchable card for directory use."""

        return {
            "id": self.id,
            "type": self.type,
            "name": self.name,
            "description": self.description,
            "tags": list(self.tags),
            "domains": list(self.domains),
            "functions": list(self.functions),
            "source": self.source,
            "source_id": self.source_id,
            "trust_level": self.trust_level,
            "version": self.version,
            "compatibility": dict(self.compatibility),
            "dependencies": list(self.dependencies),
            "catalog_status": self.catalog_status,
            "readiness": self.readiness,
            "execution_mode": self.execution_mode,
            "risk_flags": list(self.risk_flags),
            "catalog_origin": self.catalog_origin,
            "source_metadata": dict(self.source_metadata),
        }

    @property
    def path(self) -> Path:
        return Path(self.asset_path)


@dataclass(frozen=True)
class VerifiedMaintainerCapability(Capability):
    """Ephemeral verified read snapshot. Never constructed by manifest/index loaders."""
