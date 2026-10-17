from __future__ import annotations

from pathlib import Path

from .catalog import load_catalog_annotations
from .manifest import ManifestError, load_capability
from .models import Capability


DIRECTORY_TYPES = {
    "workflows": "workflow",
    "experts": "expert",
    "skills": "skill",
    "recipes": "recipe",
}


def _index_tree(
    root: Path,
    tree: Path,
    annotations: dict[tuple[str, str], dict[str, object]] | None = None,
) -> list[Capability]:
    capabilities: list[Capability] = []
    if not tree.is_dir():
        return capabilities

    for directory_name, expected_type in DIRECTORY_TYPES.items():
        type_root = tree / directory_name
        if not type_root.is_dir():
            continue
        for asset_dir in sorted(type_root.iterdir(), key=lambda path: path.name):
            if not asset_dir.is_dir() or asset_dir.is_symlink():
                continue
            try:
                capability = load_capability(
                    asset_dir,
                    root,
                    (annotations or {}).get((expected_type, asset_dir.name)),
                )
            except ManifestError:
                continue
            if capability.type != expected_type:
                continue
            capabilities.append(capability)

    return sorted(capabilities, key=lambda item: (item.type, item.id))


def index_library(root: Path) -> list[Capability]:
    """Discover formal library assets without executing them."""

    return _index_tree(root, root / "library", load_catalog_annotations(root))


def index_repository(root: Path) -> list[Capability]:
    """Index formal and staged assets, with formal assets taking precedence."""

    annotations = load_catalog_annotations(root)
    formal = _index_tree(root, root / "library", annotations)
    seen = {(item.type, item.id) for item in formal}
    staged = [
        item
        for item in _index_tree(root, root / "staging", annotations)
        if (item.type, item.id) not in seen
    ]
    return sorted([*formal, *staged], key=lambda item: (item.type, item.id))
