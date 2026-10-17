"""Immutable C2 treatment evidence and strict canonical codecs."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Literal, Mapping

from ach.surfaces import HashIdentity
from ach.surfaces.model import _canonical_bytes, _thaw

Treatment = Literal["preserve_candidate", "advisory_candidate", "defer", "unknown"]
_TREATMENTS = frozenset({"preserve_candidate", "advisory_candidate", "defer", "unknown"})
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PATH_DRIVE = re.compile(r"^[A-Za-z]:")


def _path(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip() or value.startswith(("/", "\\")) or _PATH_DRIVE.match(value):
        raise ValueError(f"{name} must be a relative POSIX path")
    if value != value.replace("\\", "/") or any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError(f"{name} must be a normalized relative path")
    return value


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        if not all(isinstance(k, str) for k in value):
            raise ValueError("mapping keys must be strings")
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError(f"unsupported value: {type(value).__name__}")


def _hash_identity(value: Any) -> HashIdentity:
    if isinstance(value, HashIdentity):
        return value
    if not isinstance(value, Mapping) or set(value) - {"sha256", "state", "reason"}:
        raise ValueError("invalid hash identity")
    return HashIdentity(sha256=value.get("sha256"), state=value.get("state"), reason=value.get("reason"))


@dataclass(frozen=True)
class Range:
    relative_path: str
    start_line: int
    end_line: int
    anchor: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "relative_path", _path(self.relative_path, "relative_path"))
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 1 for v in (self.start_line, self.end_line)):
            raise ValueError("range lines must be positive integers")
        if self.end_line < self.start_line or not isinstance(self.anchor, str) or not self.anchor.strip():
            raise ValueError("invalid range")


@dataclass(frozen=True)
class ExcludedRange(Range):
    reason: str

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("excluded range reason must be non-empty")


@dataclass(frozen=True)
class DependencyEvidence:
    kind: str
    relative_path: str
    start_line: int
    end_line: int
    reason: str
    member_surface_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.kind, str) or not self.kind.strip():
            raise ValueError("dependency kind must be non-empty")
        object.__setattr__(self, "relative_path", _path(self.relative_path, "dependency relative_path"))
        if any(isinstance(v, bool) or not isinstance(v, int) or v < 1 for v in (self.start_line, self.end_line)):
            raise ValueError("invalid dependency lines")
        if self.end_line < self.start_line or not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("invalid dependency evidence")
        if self.member_surface_id is not None and (not isinstance(self.member_surface_id, str) or not self.member_surface_id):
            raise ValueError("member_surface_id must be a non-empty string")


@dataclass(frozen=True)
class KnowledgeUnit:
    unit_id: str
    source_identity: str
    primary_source_path: str
    member_surface_ids: tuple[str, ...]
    source_ranges: tuple[Range, ...]
    retained_ranges: tuple[Range, ...]
    excluded_ranges: tuple[ExcludedRange, ...]
    dependency_evidence: tuple[DependencyEvidence, ...]
    semantic_roles: tuple[str, ...]
    signals: tuple[str, ...]
    aggregation_basis: Mapping[str, object]
    member_evidence_revisions: Mapping[str, str]
    source_file_hashes: Mapping[str, HashIdentity]
    treatment: Treatment
    treatment_reasons: tuple[str, ...]
    policy_version: str
    treatment_version: str
    evidence_revision: str
    provenance_snapshot: Mapping[str, object] = MappingProxyType({})

    def __post_init__(self) -> None:
        digest = self.unit_id.removeprefix("knowledge-unit:v1:") if isinstance(self.unit_id, str) else ""
        if not isinstance(self.unit_id, str) or not self.unit_id.startswith("knowledge-unit:v1:") or not _HEX64.fullmatch(digest):
            raise ValueError("unit_id must use knowledge-unit:v1:<sha256>")
        if not isinstance(self.source_identity, str) or not self.source_identity.strip():
            raise ValueError("source_identity must be non-empty")
        object.__setattr__(self, "primary_source_path", _path(self.primary_source_path, "primary_source_path"))
        members = tuple(self.member_surface_ids)
        if not members or tuple(sorted(set(members))) != members or any(not isinstance(v, str) or not v for v in members):
            raise ValueError("member_surface_ids must be sorted and unique")
        for item in (*self.source_ranges, *self.retained_ranges, *self.excluded_ranges):
            if not isinstance(item, Range):
                raise ValueError("ranges must contain Range values")
        if self.treatment not in _TREATMENTS or not self.treatment_reasons:
            raise ValueError("treatment and treatment_reasons are required")
        if not all(isinstance(item, DependencyEvidence) for item in self.dependency_evidence):
            raise ValueError("dependency_evidence has invalid values")
        if any(item.relative_path != self.primary_source_path for item in (*self.source_ranges, *self.retained_ranges, *self.excluded_ranges, *self.dependency_evidence)):
            raise ValueError("unit ranges and dependencies must use primary source path")
        source_ranges = tuple(sorted(self.source_ranges, key=lambda r: (r.start_line, r.end_line, r.anchor)))
        if any(a.end_line >= b.start_line for a, b in zip(source_ranges, source_ranges[1:])):
            raise ValueError("overlapping source ranges")
        if not source_ranges and not (self.treatment == "unknown" and any("range" in r or "evidence" in r for r in self.treatment_reasons)):
            raise ValueError("source ranges are required unless the unit is explicitly unknown")
        if any(not any(base.start_line <= item.start_line and item.end_line <= base.end_line for base in source_ranges) for item in (*self.retained_ranges, *self.excluded_ranges)):
            raise ValueError("retained and excluded ranges must be within source ranges")
        if any(a.start_line <= b.end_line and b.start_line <= a.end_line for a in self.retained_ranges for b in self.excluded_ranges):
            raise ValueError("retained and excluded ranges cannot overlap")
        hashes = {p: _hash_identity(v) for p, v in self.source_file_hashes.items()}
        if source_ranges and self.primary_source_path not in hashes:
            raise ValueError("source_file_hashes must cover source ranges")
        if set(self.member_evidence_revisions) != set(members) or any(not isinstance(v, str) or not _HEX64.fullmatch(v) for v in self.member_evidence_revisions.values()):
            raise ValueError("member evidence revisions must cover members")
        if any(not isinstance(path, str) or _path(path, "source_file_hash path") != path for path in hashes) or (hashes and set(hashes) != {self.primary_source_path}):
            raise ValueError("source_file_hashes must match the unit source path")
        if any(not isinstance(value, str) for value in (*self.semantic_roles, *self.signals)):
            raise ValueError("semantic roles and signals must be strings")
        if not isinstance(self.policy_version, str) or not self.policy_version.strip() or not isinstance(self.treatment_version, str) or not self.treatment_version.strip():
            raise ValueError("policy and treatment versions must be non-empty")
        if not isinstance(self.evidence_revision, str) or not _HEX64.fullmatch(self.evidence_revision):
            raise ValueError("evidence_revision must be a SHA-256")
        object.__setattr__(self, "member_surface_ids", members)
        object.__setattr__(self, "source_ranges", source_ranges)
        object.__setattr__(self, "retained_ranges", tuple(self.retained_ranges))
        object.__setattr__(self, "excluded_ranges", tuple(self.excluded_ranges))
        object.__setattr__(self, "semantic_roles", tuple(sorted(set(self.semantic_roles))))
        object.__setattr__(self, "signals", tuple(sorted(set(self.signals))))
        object.__setattr__(self, "treatment_reasons", tuple(sorted(set(self.treatment_reasons))))
        object.__setattr__(self, "aggregation_basis", _freeze(self.aggregation_basis))
        object.__setattr__(self, "member_evidence_revisions", MappingProxyType(dict(sorted(self.member_evidence_revisions.items()))))
        object.__setattr__(self, "source_file_hashes", MappingProxyType(dict(sorted(hashes.items()))))
        object.__setattr__(self, "provenance_snapshot", _freeze(self.provenance_snapshot))


@dataclass(frozen=True)
class KnowledgeTreatmentReport:
    units: tuple[KnowledgeUnit, ...]
    errors: tuple[Mapping[str, object], ...] = ()
    package_assessment: object | None = None

    def __post_init__(self) -> None:
        units = tuple(self.units)
        if not all(isinstance(u, KnowledgeUnit) for u in units):
            raise ValueError("units must contain KnowledgeUnit values")
        if len({u.unit_id for u in units}) != len(units):
            raise ValueError("duplicate unit_id")
        members = [sid for u in units for sid in u.member_surface_ids]
        if len(members) != len(set(members)):
            raise ValueError("duplicate surface membership")
        frozen_errors = []
        for error in self.errors:
            if not isinstance(error, Mapping) or set(error) != {"source_identity", "relative_path", "surface_id", "reason"}:
                raise ValueError("invalid report error")
            frozen_errors.append(_freeze(error))
        object.__setattr__(self, "units", tuple(sorted(units, key=lambda u: u.unit_id)))
        object.__setattr__(self, "errors", tuple(frozen_errors))
        object.__setattr__(self, "package_assessment", _freeze(self.package_assessment))


def _range_dict(item: Range | ExcludedRange) -> dict[str, object]:
    result = {"relative_path": item.relative_path, "start_line": item.start_line, "end_line": item.end_line, "anchor": item.anchor}
    if isinstance(item, ExcludedRange):
        result["reason"] = item.reason
    return result


def _dependency_dict(item: DependencyEvidence) -> dict[str, object]:
    return {"kind": item.kind, "relative_path": item.relative_path, "start_line": item.start_line, "end_line": item.end_line, "reason": item.reason, "member_surface_id": item.member_surface_id}


def _hash_dict(value: HashIdentity) -> dict[str, object]:
    return {"sha256": value.sha256, "state": value.state, "reason": value.reason}


def unit_to_dict(unit: KnowledgeUnit) -> dict[str, object]:
    return {
        "aggregation_basis": _thaw(unit.aggregation_basis), "dependency_evidence": [_dependency_dict(v) for v in unit.dependency_evidence],
        "evidence_revision": unit.evidence_revision, "excluded_ranges": [_range_dict(v) for v in unit.excluded_ranges],
        "member_evidence_revisions": dict(unit.member_evidence_revisions), "member_surface_ids": list(unit.member_surface_ids),
        "policy_version": unit.policy_version, "primary_source_path": unit.primary_source_path,
        "provenance_snapshot": _thaw(unit.provenance_snapshot), "retained_ranges": [_range_dict(v) for v in unit.retained_ranges],
        "semantic_roles": list(unit.semantic_roles), "signals": list(unit.signals),
        "source_file_hashes": {p: _hash_dict(v) for p, v in unit.source_file_hashes.items()},
        "source_identity": unit.source_identity, "source_ranges": [_range_dict(v) for v in unit.source_ranges],
        "treatment": unit.treatment, "treatment_reasons": list(unit.treatment_reasons), "treatment_version": unit.treatment_version,
        "unit_id": unit.unit_id,
    }


_UNIT_FIELDS = frozenset({"aggregation_basis", "dependency_evidence", "evidence_revision", "excluded_ranges", "member_evidence_revisions", "member_surface_ids", "policy_version", "primary_source_path", "provenance_snapshot", "retained_ranges", "semantic_roles", "signals", "source_file_hashes", "source_identity", "source_ranges", "treatment", "treatment_reasons", "treatment_version", "unit_id"})
_RANGE_FIELDS = frozenset({"relative_path", "start_line", "end_line", "anchor"})
_EXCLUDED_FIELDS = _RANGE_FIELDS | {"reason"}
_DEPENDENCY_FIELDS = frozenset({"kind", "relative_path", "start_line", "end_line", "reason", "member_surface_id"})


def _range_from(data: Mapping[str, object], excluded: bool = False) -> Range:
    expected = _EXCLUDED_FIELDS if excluded else _RANGE_FIELDS
    if not isinstance(data, Mapping) or set(data) != expected:
        raise ValueError("range has missing or unknown fields")
    if excluded:
        return ExcludedRange(data["relative_path"], data["start_line"], data["end_line"], data["anchor"], data["reason"])
    return Range(data["relative_path"], data["start_line"], data["end_line"], data["anchor"])


def unit_from_dict(data: Mapping[str, object]) -> KnowledgeUnit:
    if not isinstance(data, Mapping) or set(data) != _UNIT_FIELDS:
        raise ValueError("knowledge unit has missing or unknown fields")
    if not all(isinstance(v, Mapping) for v in (data["aggregation_basis"], data["member_evidence_revisions"], data["source_file_hashes"], data["provenance_snapshot"])):
        raise ValueError("knowledge unit mappings are invalid")
    if not isinstance(data["dependency_evidence"], list):
        raise ValueError("dependency_evidence must be an array")
    dependencies = []
    for item in data["dependency_evidence"]:
        if not isinstance(item, Mapping) or set(item) != _DEPENDENCY_FIELDS:
            raise ValueError("dependency has missing or unknown fields")
        dependencies.append(DependencyEvidence(**item))
    try:
        unit = KnowledgeUnit(
            unit_id=data["unit_id"], source_identity=data["source_identity"], primary_source_path=data["primary_source_path"],
            member_surface_ids=tuple(data["member_surface_ids"]), source_ranges=tuple(_range_from(v) for v in data["source_ranges"]),
            retained_ranges=tuple(_range_from(v) for v in data["retained_ranges"]), excluded_ranges=tuple(_range_from(v, True) for v in data["excluded_ranges"]),
            dependency_evidence=tuple(dependencies), semantic_roles=tuple(data["semantic_roles"]), signals=tuple(data["signals"]), aggregation_basis=data["aggregation_basis"],
            member_evidence_revisions=data["member_evidence_revisions"], source_file_hashes={p: _hash_identity(v) for p, v in data["source_file_hashes"].items()},
            treatment=data["treatment"], treatment_reasons=tuple(data["treatment_reasons"]), policy_version=data["policy_version"], treatment_version=data["treatment_version"], evidence_revision=data["evidence_revision"], provenance_snapshot=data["provenance_snapshot"],
        )
    except (TypeError, KeyError, ValueError) as exc:
        raise ValueError("invalid knowledge unit") from exc
    if unit_id_for(unit) != unit.unit_id or evidence_revision_for(unit) != unit.evidence_revision:
        raise ValueError("knowledge unit identity or evidence_revision does not match fields")
    return unit


def unit_id_for(unit: KnowledgeUnit) -> str:
    payload = {"source_identity": unit.source_identity, "primary_source_path": unit.primary_source_path, "member_surface_ids": list(unit.member_surface_ids), "aggregation_basis": _thaw(unit.aggregation_basis)}
    return "knowledge-unit:v1:" + hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def evidence_revision_for(unit: KnowledgeUnit) -> str:
    payload = unit_to_dict(unit)
    payload.pop("evidence_revision", None)
    return hashlib.sha256(_canonical_bytes(payload)).hexdigest()


def units_to_json(units: tuple[KnowledgeUnit, ...] | list[KnowledgeUnit]) -> str:
    return json.dumps({"units": [unit_to_dict(u) for u in sorted(units, key=lambda u: u.unit_id)]}, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def units_from_json(data: str) -> tuple[KnowledgeUnit, ...]:
    try:
        parsed = json.loads(data)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid knowledge units JSON") from exc
    if not isinstance(parsed, Mapping) or set(parsed) != {"units"} or not isinstance(parsed["units"], list):
        raise ValueError("knowledge units JSON must contain only units array")
    units = tuple(unit_from_dict(item) for item in parsed["units"])
    if len({u.unit_id for u in units}) != len(units) or len({sid for u in units for sid in u.member_surface_ids}) != sum(len(u.member_surface_ids) for u in units):
        raise ValueError("duplicate unit or surface membership")
    return tuple(sorted(units, key=lambda u: u.unit_id))


def report_to_dict(report: KnowledgeTreatmentReport) -> dict[str, object]:
    if not isinstance(report, KnowledgeTreatmentReport):
        raise TypeError("report must be a KnowledgeTreatmentReport")
    return {"errors": [_thaw(e) for e in report.errors], "package_assessment": _thaw(report.package_assessment), "units": [unit_to_dict(u) for u in report.units]}


def report_from_dict(data: Mapping[str, object]) -> KnowledgeTreatmentReport:
    if not isinstance(data, Mapping) or set(data) != {"errors", "package_assessment", "units"} or not isinstance(data["units"], list) or not isinstance(data["errors"], list):
        raise ValueError("knowledge treatment report has missing or unknown fields")
    return KnowledgeTreatmentReport(tuple(unit_from_dict(item) for item in data["units"]), tuple(data["errors"]), data["package_assessment"])


def report_to_json(report: KnowledgeTreatmentReport) -> str:
    return json.dumps(report_to_dict(report), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def report_from_json(data: str) -> KnowledgeTreatmentReport:
    try:
        parsed = json.loads(data)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid knowledge treatment report JSON") from exc
    return report_from_dict(parsed)


def knowledge_unit_to_json(unit: KnowledgeUnit) -> str:
    return units_to_json((unit,))


def knowledge_unit_from_json(data: str) -> KnowledgeUnit:
    units = units_from_json(data)
    if len(units) != 1:
        raise ValueError("knowledge unit JSON must contain exactly one unit")
    return units[0]


knowledge_units_to_json = units_to_json
knowledge_units_from_json = units_from_json
treatment_report_to_json = report_to_json
treatment_report_from_json = report_from_json
knowledge_treatment_report_to_json = report_to_json
knowledge_treatment_report_from_json = report_from_json
