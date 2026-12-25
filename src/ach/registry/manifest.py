from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

from .catalog import CatalogAnnotationError, build_catalog_metadata
from .models import Capability


VALID_TYPES = {"workflow", "expert", "skill", "recipe"}
VALID_TRUST_LEVELS = {"trusted", "reviewed", "unreviewed", "blocked"}


class ManifestError(ValueError):
    """Raised when a capability manifest cannot be used safely."""


def _string_list(value: Any, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ManifestError(f"{field_name} must be an array of strings")
    return list(value)


def _search_field(value: Any) -> bool:
    if isinstance(value, dict):
        return value.keys() <= {"zh", "en"} and all(isinstance(v, str) for v in value.values())
    return isinstance(value, str) or (isinstance(value, list) and all(isinstance(v, str) for v in value))


def load_capability(
    asset_dir: Path,
    root: Path,
    catalog_override: dict[str, Any] | None = None,
) -> Capability:
    manifest_path = asset_dir / "manifest.toml"
    if not manifest_path.is_file():
        raise ManifestError(f"missing manifest.toml: {asset_dir}")

    try:
        raw = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ManifestError(f"invalid manifest.toml: {manifest_path}: {exc}") from exc

    required = {"id", "type", "name", "body"}
    missing = sorted(field for field in required if not raw.get(field))
    if missing:
        raise ManifestError(f"missing manifest fields {', '.join(missing)}: {manifest_path}")

    asset_id = raw["id"]
    asset_type = raw["type"]
    if not isinstance(asset_id, str) or not isinstance(asset_type, str):
        raise ManifestError(f"id and type must be strings: {manifest_path}")
    if asset_type not in VALID_TYPES:
        raise ManifestError(f"unsupported capability type {asset_type!r}: {manifest_path}")

    body_name = raw["body"]
    if not isinstance(body_name, str) or Path(body_name).is_absolute() or ".." in Path(body_name).parts:
        raise ManifestError(f"body must be a relative path inside the asset: {manifest_path}")
    body_path = asset_dir / body_name
    if not body_path.is_file() or body_path.is_symlink():
        raise ManifestError(f"body file is missing or symlinked: {body_path}")

    trust_level = raw.get("trust_level", "unreviewed")
    if trust_level not in VALID_TRUST_LEVELS:
        raise ManifestError(f"unsupported trust_level {trust_level!r}: {manifest_path}")

    catalog_raw = raw.get("catalog", {})
    if not isinstance(catalog_raw, dict):
        raise ManifestError(f"catalog must be a table: {manifest_path}")

    try:
        relative_asset_path = asset_dir.relative_to(root).as_posix()
    except ValueError as exc:
        raise ManifestError(f"asset is outside repository root: {asset_dir}") from exc

    tags = _string_list(raw.get("tags"), "tags")
    domains = _string_list(raw.get("domains"), "domains")
    permissions = dict(raw.get("permissions", {}))
    compatibility = dict(raw.get("compatibility", {}))
    dependencies = _string_list(raw.get("dependencies"), "dependencies")
    try:
        catalog = build_catalog_metadata(
            manifest_catalog=catalog_raw,
            sidecar_override=catalog_override,
            formal=relative_asset_path.split("/", 1)[0] == "library",
            trust_level=str(trust_level),
            name=str(raw["name"]),
            description=str(raw.get("description", "")),
            tags=tags,
            declared_domains=domains,
            permissions=permissions,
            dependencies=dependencies,
        )
    except CatalogAnnotationError as exc:
        raise ManifestError(f"invalid catalog metadata: {manifest_path}: {exc}") from exc

    return Capability(
        id=asset_id,
        type=asset_type,
        name=str(raw["name"]),
        description=str(raw.get("description", "")),
        body=body_path.read_text(encoding="utf-8"),
        body_path=body_name,
        asset_path=relative_asset_path,
        tags=tags,
        domains=catalog["domains"],
        functions=catalog["functions"],
        source=str(raw.get("source", "local")),
        source_id=str(raw.get("source_id", "")),
        trust_level=str(trust_level),
        version=str(raw.get("version", "0.1.0")),
        permissions=permissions,
        compatibility=compatibility,
        dependencies=dependencies,
        catalog_status=catalog["catalog_status"],
        readiness=catalog["readiness"],
        execution_mode=catalog["execution_mode"],
        risk_flags=catalog["risk_flags"],
        catalog_origin=catalog["catalog_origin"],
        source_metadata={
            **dict(raw.get("source_metadata", {})),
            **{key: raw[key] for key in ("display_name", "displayName", "display_names", "display_name_zh",
                                         "display_name_en", "purpose_name", "profession", "summary", "aliases",
                                         "triggers", "description_zh", "description_en")
               if key in raw and _search_field(raw[key])},
        },
    )
