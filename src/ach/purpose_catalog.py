"""Build a body-free functional directory from the fixed review catalog."""
from __future__ import annotations

from copy import deepcopy
from collections import Counter
import re

from .review_catalog import validate_catalog


def _trigger_hints(descriptions):
    """Review candidates only. Never use a free-text list to grant an alias or permission."""
    hints = []
    label = r"(?:^|[。；\n.]|\s)触发词(?:包括但不限于)?\s*[:：]\s*([^。；\n]{1,512})(?=[。；\n]|$)"
    for text in descriptions:
        for group in re.findall(label, text):
            if "：" in group or ":" in group:
                continue
            for part in re.split(r"[、，,]|(?<=」)\s*(?=「)", group):
                value = part.strip(" .「」‘’“”\"'")
                if 2 <= len(value) <= 40 and value not in hints:
                    hints.append(value)
    return hints[:24]


def lint_review_choice_catalog(capabilities, *, items=False):
    """Report missing declarations on the verified read snapshot, without inferring readiness."""
    rows = []
    counts = Counter()
    statuses = {key: Counter() for key in ("readiness", "dependency_readiness", "dependencies_status",
                                           "triggers_status", "display_name_source", "trigger_source")}
    for cap in capabilities:
        meta = cap.source_metadata
        hints = _trigger_hints(meta.get("purpose_descriptions", [cap.description]))
        status = {
            "readiness": cap.readiness,
            "dependency_readiness": meta.get("dependency_readiness", "unverified"),
            "dependencies_status": meta.get("dependencies_status", "unknown"),
            "triggers_status": meta.get("triggers_status", "unknown"),
            "display_name_source": "declared" if meta.get("display_names") else (
                "supplemental" if meta.get("supplemental_names") else "missing"),
            "trigger_source": "declared" if cap.tags else "description_only" if hints else "missing",
        }
        for key, value in status.items():
            statuses[key][value] += 1
        checks = {
            "description_zh": "description_zh" in meta["purpose_evidence"]["fields"],
            "chinese_description": re.search(r"[\u3400-\u9fff]", cap.description),
            "display_name": meta.get("display_names"),
            "usable_display_name": meta.get("display_names") or meta.get("supplemental_names"),
            "triggers": cap.tags,
            "chinese_triggers": any(re.search(r"[\u3400-\u9fff]", v) for v in cap.tags),
            "declared_version": meta.get("declared_version", "unknown") != "unknown",
        }
        missing = [name for name, present in checks.items() if not present]
        counts.update(missing)
        rows.append({"id": cap.id, "type": cap.type, "missing": missing, **status,
                     **({"description_trigger_hints": hints} if hints else {})})
    return {"scope": "verified_review_choice_capabilities", "checked": len(rows),
            "status_counts": {name: dict(counter) for name, counter in statuses.items()},
            "missing_counts": dict(counts), **({"items": rows} if items else {})}


def build_review_choice_catalog(review_catalog: dict, *, acquired=()) -> list[dict]:
    """Return one card per review item, enriching only verified acquired reads.

    ``acquired`` accepts ``ReviewChoiceLibrary.read`` results. The review record
    itself is deliberately excluded from returned cards.
    """
    validate_catalog(review_catalog)
    if not isinstance(acquired, (list, tuple)):
        raise ValueError("acquired verified reads must be a list or tuple")
    source = review_catalog.get("source")
    if not isinstance(source, dict) or not isinstance(source.get("commit"), str):
        raise ValueError("fixed review catalog source required")

    by_id = {}
    for item in review_catalog["items"]:
        asset_id = item.get("asset_id") if isinstance(item, dict) else None
        if not isinstance(asset_id, str) or "/" not in asset_id:
            raise ValueError("review catalog asset identity required")
        kind, identifier = asset_id.split("/", 1)
        if kind not in {"skills", "experts"} or not identifier or asset_id in by_id:
            raise ValueError("invalid or duplicate review catalog asset")
        by_id[asset_id] = {
            "id": identifier, "type": "skill" if kind == "skills" else "expert",
            "name": identifier, "description": "", "triggers": [], "tags": [],
            "dependencies": [], "compatibility": {}, "version": source["commit"],
            "declared_version": "unknown", "source": "review-choice-catalog",
            "source_id": source.get("repository", ""), "catalog_status": "not_acquired",
            "readiness": "unknown", "execution_mode": "unknown", "trust_level": "unreviewed",
            "source_metadata": {
                "purpose_status": "unknown", "purpose_source": "unknown",
                "triggers_status": "unknown", "dependencies_status": "unknown",
                "compatibility_status": "unknown", "declared_version": "unknown",
                "source_commit": source["commit"], "review_version": item.get("review_version", "unknown"),
            },
        }

    for value in acquired:
        if not isinstance(value, dict) or value.get("filesystem_verified") is not True:
            raise ValueError("acquired entries must be filesystem-verified reads")
        if (not isinstance(value.get("description", ""), str)
                or any(not isinstance(value.get(field, []), list)
                       or any(not isinstance(item, str) for item in value.get(field, []))
                       for field in ("triggers", "dependencies"))
                or not isinstance(value.get("compatibility", {}), dict)
                or not isinstance(value.get("version", ""), str)
                or not isinstance(value.get("declared_version", ""), str)):
            raise ValueError("verified package metadata has invalid field types")
        asset_id = ("skills/" if value.get("type") == "skill" else "experts/" if value.get("type") == "expert" else "") + str(value.get("id", ""))
        if asset_id not in by_id:
            raise ValueError("verified asset is not present in the fixed review catalog")
        card = by_id[asset_id]
        metadata = value.get("catalog_source_metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("verified package provenance is required")
        if (metadata.get("source_repository") != source["repository"]
                or metadata.get("source_commit") != source["commit"]
                or metadata.get("review_version") != card["source_metadata"]["review_version"]):
            raise ValueError("verified asset repository or version does not match the fixed review catalog")
        for field in ("description", "triggers", "dependencies", "compatibility", "version", "declared_version"):
            if field in value:
                card[field] = deepcopy(value[field])
        card["tags"] = list(card["triggers"])
        card["catalog_status"] = "acquired"
        card["source_metadata"].update(deepcopy(value.get("catalog_source_metadata", {})))
        if card["source_metadata"].get("purpose_status") == "unknown":
            card["description"], card["triggers"], card["tags"] = "", [], []
    return list(by_id.values())
