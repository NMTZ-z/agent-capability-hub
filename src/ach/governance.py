from __future__ import annotations

import json
import os
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from .feedback import normalize_evidence_reference
from .registry.catalog import load_catalog_annotations
from .registry.indexer import index_repository
from .registry.store import CapabilityStore


PROMOTION_ORDER = ("indexed", "candidate", "pilot", "enabled")
PROMOTION_TARGETS = set(PROMOTION_ORDER[1:])
WITHDRAWAL_TARGETS = {"suspended", "deprecated"}
_CAPABILITY_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_REASON_MAX_LENGTH = 1000
_DECISION_SOURCE_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_COHORT_ID_PATTERN = _DECISION_SOURCE_PATTERN
_MAX_PROMPT_ONLY_COHORT_MEMBERS = 200
_PROMPT_ONLY_PERMISSION_FIELDS = {
    "filesystem_read",
    "filesystem_write",
    "network",
    "shell",
    "subprocess",
    "credentials",
}
_PROMPT_ONLY_BODY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "external_url",
        re.compile(r"https?://|www\.", re.IGNORECASE),
    ),
    (
        "executable_code_fence",
        re.compile(
            r"```(?:bash|sh|shell|powershell|python|javascript|typescript|js|ts|ruby|go|rust|sql)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "executable_command",
        re.compile(
            r"(?:^|\s)(?:curl|wget|npm|pip|python|node|bash|powershell|chmod|sudo|git|songsee|gifgrep)\b",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
    (
        "external_tool_instruction",
        re.compile(
            r"\b(?:web[_ -]?search|playwright|selenium|requests\.|mcp)\b",
            re.IGNORECASE,
        ),
    ),
)


class PromotionError(ValueError):
    """Raised when an explicit catalog governance decision cannot be safely applied."""


def promote_capability(
    root: Path,
    *,
    capability_id: str,
    capability_type: str,
    target_status: str,
    reason: str,
    evidence_refs: Sequence[str],
    confirm: bool = False,
    decision_source: str = "cli",
) -> dict[str, Any]:
    """Apply one reviewed lifecycle promotion and append its audit decision."""

    return _change_catalog_status(
        root,
        capability_id=capability_id,
        capability_type=capability_type,
        target_status=target_status,
        reason=reason,
        evidence_refs=evidence_refs,
        confirm=confirm,
        decision_source=decision_source,
        operation="promotion",
    )


def promote_prompt_only_cohort(
    root: Path,
    *,
    cohort_id: str,
    members: Sequence[Mapping[str, str]],
    reason: str,
    evidence_refs: Sequence[str],
    confirm: bool = False,
    decision_source: str = "cli",
) -> dict[str, Any]:
    """Enable one statically reviewed, body-only cohort in one audited write.

    This is deliberately narrower than ``promote_capability``. It is the
    static fast lane for formal, reviewed/trusted prompt-only assets whose
    body can be read through ACH without a native Agent adapter. It never
    moves staging assets, installs Skills, changes trust, or proves native
    host compatibility.
    """

    normalized_members = _normalize_cohort_members(members)
    if not isinstance(cohort_id, str) or not _COHORT_ID_PATTERN.fullmatch(cohort_id):
        raise PromotionError("cohort_id must be a short identifier")
    if len(normalized_members) > _MAX_PROMPT_ONLY_COHORT_MEMBERS:
        raise PromotionError(
            f"prompt-only cohort cannot exceed {_MAX_PROMPT_ONLY_COHORT_MEMBERS} members"
        )
    normalized_evidence_refs = _validate_request(
        capability_id=normalized_members[0]["id"],
        capability_type=normalized_members[0]["type"],
        target_status="enabled",
        reason=reason,
        evidence_refs=evidence_refs,
        decision_source=decision_source,
        allowed_targets={"enabled"},
        operation="cohort promotion",
    )

    if not confirm:
        return {
            "ok": False,
            "status": "confirmation_required",
            "changed": False,
            "cohort_id": cohort_id,
            "count": len(normalized_members),
            "members": normalized_members,
            "reason": "cohort promotion requires explicit confirm=true",
        }

    capabilities = index_repository(root)
    by_key = {(item.type, item.id): item for item in capabilities}
    selected = []
    blockers: dict[str, list[str]] = {}
    for member in normalized_members:
        key = (member["type"], member["id"])
        capability = by_key.get(key)
        if capability is None:
            blockers[f"{member['type']}:{member['id']}"] = ["capability_not_found"]
            continue
        member_blockers = _prompt_only_fast_lane_blockers(root, capability)
        if member_blockers:
            blockers[f"{member['type']}:{member['id']}"] = member_blockers
        else:
            selected.append(capability)
    if blockers:
        details = "; ".join(
            f"{key}: {', '.join(values)}" for key, values in sorted(blockers.items())
        )
        raise PromotionError(f"prompt-only cohort rejected: {details}")

    annotations_path = root / "catalog" / "annotations.toml"
    audit_path = root / "catalog" / "promotion-log.jsonl"
    old_annotations = annotations_path.read_text(encoding="utf-8") if annotations_path.is_file() else None
    old_audit = audit_path.read_text(encoding="utf-8") if audit_path.is_file() else None
    new_annotations = old_annotations or ""
    decisions: list[dict[str, Any]] = []
    for capability in selected:
        new_annotations = _upsert_status(
            new_annotations,
            capability_type=capability.type,
            capability_id=capability.id,
            target_status="enabled",
        )
        decisions.append(
            {
                "decision_id": str(uuid.uuid4()),
                "decided_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                "source": decision_source,
                "action": "cohort_promotion",
                "fast_lane": "prompt_only_static",
                "cohort_id": cohort_id,
                "capability_id": capability.id,
                "capability_type": capability.type,
                "from_status": capability.catalog_status,
                "to_status": "enabled",
                "reason": reason.strip(),
                "evidence_refs": normalized_evidence_refs,
                "capability_version": capability.version,
                "trust_level": capability.trust_level,
            }
        )

    audit_base = old_audit or ""
    if audit_base and not audit_base.endswith("\n"):
        audit_base += "\n"
    new_audit = audit_base + "".join(
        json.dumps(decision, ensure_ascii=False, sort_keys=True) + "\n"
        for decision in decisions
    )

    _atomic_write_text(annotations_path, new_annotations)
    try:
        load_catalog_annotations(root)
        updated = index_repository(root)
        with CapabilityStore(root / "registry" / "capabilities.db") as store:
            store.rebuild(updated)
        _atomic_write_text(audit_path, new_audit)
    except Exception as exc:
        try:
            _restore_text(annotations_path, old_annotations)
            restored = index_repository(root)
            with CapabilityStore(root / "registry" / "capabilities.db") as store:
                store.rebuild(restored)
            _restore_text(audit_path, old_audit)
        except Exception as rollback_exc:
            raise PromotionError(
                f"cohort promotion failed and rollback also failed: {exc}; rollback: {rollback_exc}"
            ) from rollback_exc
        raise PromotionError(f"cohort promotion was rolled back: {exc}") from exc

    return {
        "ok": True,
        "status": "cohort_promoted",
        "changed": True,
        "cohort_id": cohort_id,
        "fast_lane": "prompt_only_static",
        "count": len(selected),
        "types": sorted({item.type for item in selected}),
        "members": [
            {
                "id": capability.id,
                "type": capability.type,
                "version": capability.version,
                "from_status": capability.catalog_status,
                "to_status": "enabled",
                "trust_level": capability.trust_level,
            }
            for capability in selected
        ],
        "decisions": decisions,
        "paths": {
            "annotations": "catalog/annotations.toml",
            "audit_log": "catalog/promotion-log.jsonl",
            "index": "registry/capabilities.db",
        },
    }


def _normalize_cohort_members(
    members: Sequence[Mapping[str, str]],
) -> list[dict[str, str]]:
    if isinstance(members, (str, bytes)) or not isinstance(members, Sequence) or not members:
        raise PromotionError("members must be a non-empty list")
    normalized: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for member in members:
        if not isinstance(member, Mapping):
            raise PromotionError("each cohort member must be an object with id and type")
        capability_id = member.get("id")
        capability_type = member.get("type")
        if not isinstance(capability_id, str) or not isinstance(capability_type, str):
            raise PromotionError("each cohort member requires string id and type")
        if not _CAPABILITY_ID_PATTERN.fullmatch(capability_id):
            raise PromotionError(f"invalid cohort member id: {capability_id!r}")
        if capability_type not in {"workflow", "expert", "skill", "recipe"}:
            raise PromotionError(f"unsupported cohort member type: {capability_type!r}")
        key = (capability_type, capability_id)
        if key in seen:
            raise PromotionError(f"duplicate cohort member: {capability_type}:{capability_id}")
        seen.add(key)
        normalized.append({"id": capability_id, "type": capability_type})
    return normalized


def assess_prompt_only_candidate(root: Path, capability: Any) -> list[str]:
    """Read-only preflight using the same member and content gates as batch promotion."""
    try:
        _normalize_cohort_members([{"id": capability.id, "type": capability.type}])
    except PromotionError:
        return ["invalid_capability_identity"]
    return _prompt_only_fast_lane_blockers(root, capability)


def _prompt_only_fast_lane_blockers(root: Path, capability: Any) -> list[str]:
    blockers: list[str] = []
    if capability.catalog_status != "candidate":
        blockers.append("status_must_be_candidate")
    if capability.asset_path.split("/", 1)[0] != "library":
        blockers.append("not_formal_library_asset")
    if capability.trust_level not in {"reviewed", "trusted"}:
        blockers.append("trust_level_not_reviewed_or_trusted")
    if capability.execution_mode != "prompt_only":
        blockers.append("execution_mode_not_prompt_only")
    if capability.dependencies:
        blockers.append("dependencies_declared")
    if set(capability.permissions) < _PROMPT_ONLY_PERMISSION_FIELDS:
        blockers.append("permissions_not_explicit")
    elif any(value is not False for value in capability.permissions.values()):
        blockers.append("permission_not_false")
    if capability.compatibility.get("read_only_mcp") is not True:
        blockers.append("read_only_mcp_not_declared")
    if "ACH normalized boundary" not in capability.body:
        blockers.append("normalized_boundary_missing")
    if len(capability.body.splitlines()) > 260:
        blockers.append("body_too_long_for_fast_lane")
    for name, pattern in _PROMPT_ONLY_BODY_PATTERNS:
        if pattern.search(capability.body):
            blockers.append(name)

    asset_dir = root / capability.asset_path
    if not asset_dir.is_dir() or asset_dir.is_symlink():
        blockers.append("asset_directory_missing_or_symlinked")
        return sorted(set(blockers))
    expected_names = {"manifest.toml", capability.body_path}
    actual_names = set()
    for path in asset_dir.iterdir():
        if path.is_symlink():
            blockers.append("symlinked_asset_file")
        actual_names.add(path.name)
    if actual_names != expected_names:
        blockers.append("asset_must_contain_only_manifest_and_body")
    if capability.body_path not in {"PLAYBOOK.md", "SKILL.md"}:
        blockers.append("unexpected_prompt_body_name")
    return sorted(set(blockers))


def withdraw_capability(
    root: Path,
    *,
    capability_id: str,
    capability_type: str,
    target_status: str,
    reason: str,
    evidence_refs: Sequence[str],
    confirm: bool = False,
    decision_source: str = "cli",
) -> dict[str, Any]:
    """Move an active capability to a terminal withdrawn status with evidence."""

    return _change_catalog_status(
        root,
        capability_id=capability_id,
        capability_type=capability_type,
        target_status=target_status,
        reason=reason,
        evidence_refs=evidence_refs,
        confirm=confirm,
        decision_source=decision_source,
        operation="withdrawal",
    )


def _change_catalog_status(
    root: Path,
    *,
    capability_id: str,
    capability_type: str,
    target_status: str,
    reason: str,
    evidence_refs: Sequence[str],
    confirm: bool,
    decision_source: str,
    operation: str,
) -> dict[str, Any]:
    if operation not in {"promotion", "withdrawal"}:
        raise PromotionError(f"unsupported catalog governance operation: {operation!r}")

    if not confirm:
        return {
            "ok": False,
            "status": "confirmation_required",
            "changed": False,
            "capability": {"id": capability_id, "type": capability_type},
            "reason": f"{operation} requires explicit confirm=true",
        }

    normalized_evidence_refs = _validate_request(
        capability_id=capability_id,
        capability_type=capability_type,
        target_status=target_status,
        reason=reason,
        evidence_refs=evidence_refs,
        decision_source=decision_source,
        allowed_targets=PROMOTION_TARGETS if operation == "promotion" else WITHDRAWAL_TARGETS,
        operation=operation,
    )
    capabilities = index_repository(root)
    capability = next(
        (
            item
            for item in capabilities
            if item.id == capability_id and item.type == capability_type
        ),
        None,
    )
    if capability is None:
        raise PromotionError(f"capability not found: {capability_type}:{capability_id}")

    current_status = capability.catalog_status
    if operation == "promotion":
        if current_status not in PROMOTION_ORDER:
            raise PromotionError(
                f"cannot promote {capability_type}:{capability_id} from terminal status {current_status!r}"
            )
        current_index = PROMOTION_ORDER.index(current_status)
        target_index = PROMOTION_ORDER.index(target_status)
        if target_index != current_index + 1:
            raise PromotionError(
                f"promotion must advance one step: {current_status!r} -> {target_status!r}"
            )
        if target_status == "enabled" and (
            not capability.asset_path.startswith("library/")
            or capability.trust_level not in {"reviewed", "trusted"}
        ):
            raise PromotionError(
                "enabled requires a formal library asset with reviewed or trusted trust_level"
            )
    elif current_status not in PROMOTION_ORDER:
        raise PromotionError(
            f"cannot withdraw {capability_type}:{capability_id} from terminal status {current_status!r}"
        )

    annotations_path = root / "catalog" / "annotations.toml"
    audit_path = root / "catalog" / "promotion-log.jsonl"
    old_annotations = annotations_path.read_text(encoding="utf-8") if annotations_path.is_file() else None
    new_annotations = _upsert_status(
        old_annotations or "",
        capability_type=capability_type,
        capability_id=capability_id,
        target_status=target_status,
    )
    decision = {
        "decision_id": str(uuid.uuid4()),
        "decided_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "source": decision_source,
        "action": operation,
        "capability_id": capability_id,
        "capability_type": capability_type,
        "from_status": current_status,
        "to_status": target_status,
        "reason": reason.strip(),
        "evidence_refs": normalized_evidence_refs,
        "capability_version": capability.version,
        "trust_level": capability.trust_level,
    }

    _atomic_write_text(annotations_path, new_annotations)
    try:
        # Validate the sidecar before rebuilding the runtime index.
        load_catalog_annotations(root)
        updated = index_repository(root)
        with CapabilityStore(root / "registry" / "capabilities.db") as store:
            store.rebuild(updated)
        _append_jsonl(audit_path, decision)
    except Exception as exc:
        try:
            _restore_text(annotations_path, old_annotations)
            restored = index_repository(root)
            with CapabilityStore(root / "registry" / "capabilities.db") as store:
                store.rebuild(restored)
        except Exception as rollback_exc:
            raise PromotionError(
                f"{operation} failed and rollback also failed: {exc}; rollback: {rollback_exc}"
            ) from rollback_exc
        raise PromotionError(f"{operation} was rolled back: {exc}") from exc

    return {
        "ok": True,
        "status": "promoted" if operation == "promotion" else "withdrawn",
        "operation": operation,
        "changed": True,
        "capability": {
            "id": capability_id,
            "type": capability_type,
            "version": capability.version,
            "from_status": current_status,
            "to_status": target_status,
            "trust_level": capability.trust_level,
        },
        "decision": decision,
        "paths": {
            "annotations": "catalog/annotations.toml",
            "audit_log": "catalog/promotion-log.jsonl",
            "index": "registry/capabilities.db",
        },
    }


def _validate_request(
    *,
    capability_id: str,
    capability_type: str,
    target_status: str,
    reason: str,
    evidence_refs: Sequence[str],
    decision_source: str,
    allowed_targets: set[str],
    operation: str,
) -> list[str]:
    if not isinstance(capability_id, str) or not _CAPABILITY_ID_PATTERN.fullmatch(capability_id):
        raise PromotionError("capability_id must be a short identifier using letters, numbers, '.', '_' or '-'")
    if capability_type not in {"workflow", "expert", "skill", "recipe"}:
        raise PromotionError(f"unsupported capability_type: {capability_type!r}")
    if target_status not in allowed_targets:
        raise PromotionError(f"unsupported {operation} target: {target_status!r}")
    if not isinstance(reason, str):
        raise PromotionError("reason must be a string")
    normalized_reason = reason.strip()
    if not normalized_reason or len(normalized_reason) > _REASON_MAX_LENGTH:
        raise PromotionError("reason must be a non-empty single-line value of at most 1000 characters")
    if "\n" in normalized_reason or "\r" in normalized_reason:
        raise PromotionError("reason must be a single-line value")
    if isinstance(evidence_refs, (str, bytes)) or not isinstance(evidence_refs, Sequence):
        raise PromotionError("evidence_refs must be a non-empty list of references")
    if not evidence_refs:
        raise PromotionError("at least one evidence_ref is required")
    normalized_evidence_refs: list[str] = []
    for reference in evidence_refs:
        normalized_reference = normalize_evidence_reference(reference)
        if normalized_reference is None:
            raise PromotionError("evidence_ref must not be empty")
        normalized_evidence_refs.append(normalized_reference)
    if not isinstance(decision_source, str) or not _DECISION_SOURCE_PATTERN.fullmatch(decision_source):
        raise PromotionError("decision_source must be a short identifier")
    return normalized_evidence_refs


def _upsert_status(text: str, *, capability_type: str, capability_id: str, target_status: str) -> str:
    header = f'[assets."{capability_type}:{capability_id}"]'
    lines = text.splitlines(keepends=True)
    start = next((index for index, line in enumerate(lines) if line.strip() == header), None)
    status_line = f'status = "{target_status}"\n'
    if start is None:
        base = text
        if base and not base.endswith("\n"):
            base += "\n"
        if base and not base.endswith("\n\n"):
            base += "\n"
        return f"{base}{header}\n{status_line}"

    end = len(lines)
    for index in range(start + 1, len(lines)):
        if lines[index].lstrip().startswith("["):
            end = index
            break
    status_indexes = [
        index
        for index in range(start + 1, end)
        if re.match(r"^\s*status\s*=", lines[index])
    ]
    if len(status_indexes) > 1:
        raise PromotionError(f"duplicate status fields in catalog table: {header}")
    if status_indexes:
        index = status_indexes[0]
        line_ending = "\n" if lines[index].endswith("\n") else ""
        lines[index] = f'status = "{target_status}"{line_ending}'
    else:
        lines.insert(end, status_line)
    return "".join(lines)


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    existing = path.read_text(encoding="utf-8") if path.is_file() else ""
    if existing and not existing.endswith("\n"):
        existing += "\n"
    payload = existing + json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    _atomic_write_text(path, payload)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary_path = Path(temporary_name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


def _restore_text(path: Path, text: str | None) -> None:
    if text is None:
        if path.exists():
            path.unlink()
        return
    _atomic_write_text(path, text)
