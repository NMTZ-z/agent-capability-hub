"""Immutable, independently versioned C3 calibration evidence.

Calibration records are supplied by a caller that already has the source
bytes.  This module neither reads a source tree nor derives human labels from
text patterns.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal, Mapping

from ach.surfaces.model import _canonical_bytes, _freeze

from .engine import POLICY_VERSION, TREATMENT_VERSION
from .model import KnowledgeUnit, Range
from .source_gate import CLASSIFIER_VERSION, GATE_VERSION, SOURCE_CLASSES, SourceGateResult, classify_source, gate_knowledge_unit, _hash_record

CalibrationLabel = Literal[
    "correct", "false_preserve", "false_advisory", "false_defer", "false_unknown",
    "needs_split", "needs_merge", "insufficient_context",
]
AggregationQuality = Literal["aggregation_correct", "needs_merge", "needs_split", "insufficient_context"]
TreatmentQuality = Literal["correct", "incorrect", "misclassified", "mixed_boundary", "insufficient_context"]
REVIEW_LABELS = frozenset({"correct", "false_preserve", "false_advisory", "false_defer", "false_unknown", "needs_split", "needs_merge", "insufficient_context"})
AGGREGATION_QUALITIES = frozenset({"aggregation_correct", "needs_merge", "needs_split", "insufficient_context"})
TREATMENT_QUALITIES = frozenset({"correct", "incorrect", "misclassified", "mixed_boundary", "insufficient_context"})
CALIBRATION_VERSION = "c3-calibration-1"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _range_dict(item: Range) -> dict[str, Any]:
    return {"relative_path": item.relative_path, "start_line": item.start_line, "end_line": item.end_line, "anchor": item.anchor}


def _source_bytes(path: str, source: bytes | Mapping[str, bytes]) -> bytes:
    if isinstance(source, bytes):
        return source
    if isinstance(source, Mapping) and set(source) == {path} and isinstance(source[path], bytes):
        return source[path]
    raise ValueError("source bytes must provide exactly the unit source path")


@dataclass(frozen=True)
class CalibrationReview:
    unit_id: str
    evidence_revision: str
    policy_version: str
    treatment_version: str
    review_label: CalibrationLabel
    review_reasons: tuple[str, ...]
    reviewer_scope: str
    reviewer_kind: str
    human_signed: bool
    source_class: str
    aggregation_quality: AggregationQuality
    treatment_quality: TreatmentQuality
    notes: str
    source_ranges: tuple[Mapping[str, Any], ...]
    source_file_hashes: Mapping[str, Mapping[str, Any]]
    source_class_proof_revision: str
    classifier_version: str
    gate_version: str
    record_revision: str
    calibration_version: str = CALIBRATION_VERSION
    source_binding_name: str | None = None

    def __post_init__(self) -> None:
        for name, value in (("unit_id", self.unit_id), ("policy_version", self.policy_version), ("treatment_version", self.treatment_version), ("reviewer_scope", self.reviewer_scope), ("reviewer_kind", self.reviewer_kind), ("notes", self.notes), ("classifier_version", self.classifier_version), ("gate_version", self.gate_version), ("calibration_version", self.calibration_version)):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be non-empty")
        if not _HEX64.fullmatch(self.evidence_revision or "") or not _HEX64.fullmatch(self.source_class_proof_revision or ""):
            raise ValueError("review evidence revisions must be SHA-256 values")
        if self.review_label not in REVIEW_LABELS or self.aggregation_quality not in AGGREGATION_QUALITIES or self.treatment_quality not in TREATMENT_QUALITIES or self.source_class not in SOURCE_CLASSES:
            raise ValueError("unknown calibration enum")
        if not isinstance(self.human_signed, bool) or not isinstance(self.review_reasons, (tuple, list)) or not self.review_reasons or any(not isinstance(item, str) or not item.strip() for item in self.review_reasons):
            raise ValueError("review reasons are required")
        if self.source_binding_name is not None and (not isinstance(self.source_binding_name, str) or not self.source_binding_name.strip()):
            raise ValueError("source_binding_name must be non-empty when supplied")
        if not isinstance(self.source_ranges, (tuple, list)) or not self.source_ranges:
            raise ValueError("source ranges are required")
        if not isinstance(self.source_file_hashes, Mapping) or not self.source_file_hashes:
            raise ValueError("source file hashes are required")
        hashes = {}
        for path, value in self.source_file_hashes.items():
            if not isinstance(path, str) or not isinstance(value, Mapping) or set(value) != {"sha256", "state", "reason"} or value.get("state") != "complete" or not isinstance(value.get("sha256"), str) or not _HEX64.fullmatch(value["sha256"]):
                raise ValueError("calibration source hashes must be complete SHA-256 records")
            hashes[path] = _freeze(dict(value))
        ranges = []
        for item in self.source_ranges:
            if not isinstance(item, Mapping) or set(item) != {"relative_path", "start_line", "end_line", "anchor"}:
                raise ValueError("invalid calibration source range")
            try:
                Range(item["relative_path"], item["start_line"], item["end_line"], item["anchor"])
            except (TypeError, ValueError):
                raise ValueError("invalid calibration source range")
            ranges.append(_freeze(dict(item)))
        if set(hashes) != {item["relative_path"] for item in ranges}:
            raise ValueError("source hash paths must cover exactly source ranges")
        object.__setattr__(self, "review_reasons", tuple(self.review_reasons))
        object.__setattr__(self, "source_ranges", tuple(ranges))
        object.__setattr__(self, "source_file_hashes", _freeze(dict(sorted(hashes.items()))))
        if not isinstance(self.record_revision, str) or not _HEX64.fullmatch(self.record_revision) or self.record_revision != _hash(self._revision_payload()):
            raise ValueError("record_revision does not match calibration evidence")

    def _revision_payload(self) -> dict[str, Any]:
        return self.to_dict(include_revision=False)

    @property
    def source_class_evidence_revision(self) -> str:
        return self.source_class_proof_revision

    def to_dict(self, *, include_revision: bool = True) -> dict[str, Any]:
        data = {
            "calibration_version": self.calibration_version, "unit_id": self.unit_id, "evidence_revision": self.evidence_revision,
            "policy_version": self.policy_version, "treatment_version": self.treatment_version, "review_label": self.review_label,
            "review_reasons": list(self.review_reasons), "reviewer_scope": self.reviewer_scope, "reviewer_kind": self.reviewer_kind,
            "human_signed": self.human_signed, "source_class": self.source_class, "aggregation_quality": self.aggregation_quality,
            "treatment_quality": self.treatment_quality, "notes": self.notes, "source_ranges": [dict(item) for item in self.source_ranges],
            "source_file_hashes": {path: dict(value) for path, value in self.source_file_hashes.items()},
            "source_class_proof_revision": self.source_class_proof_revision, "classifier_version": self.classifier_version,
            "gate_version": self.gate_version,
        }
        if self.source_binding_name is not None:
            data["source_binding_name"] = self.source_binding_name
        if include_revision:
            data["record_revision"] = self.record_revision
        return data


def bind_review(unit: KnowledgeUnit, source: bytes | Mapping[str, bytes], *, source_gate: SourceGateResult | None = None, review_label: CalibrationLabel, review_reasons: tuple[str, ...] | list[str], reviewer_scope: str, reviewer_kind: str, human_signed: bool, notes: str, aggregation_quality: AggregationQuality | None = None, treatment_quality: TreatmentQuality | None = None, calibration_version: str = CALIBRATION_VERSION, source_binding_name: str | None = None) -> CalibrationReview:
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    raw = _source_bytes(unit.primary_source_path, source)
    expected_hash = hashlib.sha256(raw).hexdigest()
    stored = unit.source_file_hashes.get(unit.primary_source_path)
    stored_record = _hash_record(stored)
    if stored_record.get("state") != "complete" or stored_record.get("sha256") != expected_hash:
        raise ValueError("source bytes do not match the current unit source hash")
    gate = gate_knowledge_unit(unit) if source_gate is None else source_gate
    if gate != gate_knowledge_unit(unit, classifier_version=gate.classifier_version, gate_version=gate.gate_version, classification=classify_source(unit, classifier_version=gate.classifier_version)):
        raise ValueError("source gate is not derived from the current unit")
    expected_treatment = {"false_preserve": "preserve_candidate", "false_advisory": "advisory_candidate", "false_defer": "defer", "false_unknown": "unknown"}.get(review_label)
    if expected_treatment is not None and unit.treatment != expected_treatment:
        raise ValueError("false label does not match observed treatment")
    if aggregation_quality is None:
        aggregation_quality = {"needs_split": "needs_split", "needs_merge": "needs_merge", "insufficient_context": "insufficient_context"}.get(review_label, "aggregation_correct")
    if treatment_quality is None:
        treatment_quality = "correct" if review_label == "correct" else "insufficient_context" if review_label == "insufficient_context" else "misclassified" if review_label.startswith("false_") else "mixed_boundary"
    payload = {
        "calibration_version": calibration_version, "unit_id": unit.unit_id, "evidence_revision": unit.evidence_revision,
        "policy_version": unit.policy_version, "treatment_version": unit.treatment_version, "review_label": review_label,
        "review_reasons": list(review_reasons), "reviewer_scope": reviewer_scope, "reviewer_kind": reviewer_kind,
        "human_signed": human_signed, "source_class": gate.source_class, "aggregation_quality": aggregation_quality,
        "treatment_quality": treatment_quality, "notes": notes, "source_ranges": [_range_dict(item) for item in unit.source_ranges],
        "source_file_hashes": {unit.primary_source_path: {"sha256": expected_hash, "state": "complete", "reason": None}},
        "source_class_proof_revision": gate.source_class_proof, "classifier_version": gate.classifier_version, "gate_version": gate.gate_version,
    }
    if source_binding_name is not None:
        payload["source_binding_name"] = source_binding_name
    return CalibrationReview(**payload, record_revision=_hash(payload))


def bind_existing_review(record: Mapping[str, Any], unit: KnowledgeUnit, source: bytes | Mapping[str, bytes], *, source_bindings: Mapping[str, Mapping[str, Any]] | None = None, source_gate: SourceGateResult | None = None, classifier_version: str = CLASSIFIER_VERSION, gate_version: str = GATE_VERSION, calibration_version: str = CALIBRATION_VERSION) -> CalibrationReview:
    """Bind one previously saved human record to the current Unit.

    The saved label is copied verbatim.  ``ranges`` in the review dataset use
    ``"start-end"`` strings and are checked against every current Unit range.
    """
    if not isinstance(record, Mapping) or not isinstance(unit, KnowledgeUnit):
        raise TypeError("record and unit must be mappings/KnowledgeUnit")
    if record.get("unit_id") != unit.unit_id or record.get("evidence_revision") != unit.evidence_revision or record.get("policy_version") != unit.policy_version or record.get("treatment_version") != unit.treatment_version:
        raise ValueError("saved review does not match current unit revision or versions")
    binding_name = record.get("source_binding")
    binding = source_bindings.get(binding_name) if isinstance(source_bindings, Mapping) and isinstance(binding_name, str) else None
    if not isinstance(binding, Mapping):
        raise ValueError("saved review requires a known source binding")
    if binding.get("relative_path") != unit.primary_source_path:
        raise ValueError("saved review path does not match current unit")
    if record.get("package") is not None and record.get("package") != binding.get("package"):
        raise ValueError("saved review package does not match source binding")
    if record.get("relative_path") is not None and record.get("relative_path") != binding.get("relative_path"):
        raise ValueError("saved review path does not match source binding")
    binding_identity = binding.get("source_identity")
    package = binding.get("package")
    accepted_identities = {binding_identity} if isinstance(binding_identity, str) else {f"staging:{package}"}
    if unit.source_identity not in accepted_identities:
        raise ValueError("saved review source identity does not match current unit")
    raw = _source_bytes(unit.primary_source_path, source)
    current_hash = hashlib.sha256(raw).hexdigest()
    if binding.get("sha256") != current_hash or _hash_record(unit.source_file_hashes.get(unit.primary_source_path)).get("sha256") != current_hash:
        raise ValueError("saved review source hash does not match current bytes")
    expected_ranges = [f"{item.start_line}-{item.end_line}" for item in unit.source_ranges]
    if record.get("ranges") != expected_ranges:
        raise ValueError("saved review ranges do not match current unit ranges")
    gate = gate_knowledge_unit(unit, classifier_version=classifier_version, gate_version=gate_version) if source_gate is None else source_gate
    if record.get("source_class") != gate.source_class:
        raise ValueError("saved review source class does not match current provenance")
    expected_treatment = {"false_preserve": "preserve_candidate", "false_advisory": "advisory_candidate", "false_defer": "defer", "false_unknown": "unknown"}.get(record.get("review_label"))
    if expected_treatment is not None and unit.treatment != expected_treatment:
        raise ValueError("false label does not match observed treatment")
    if "observed_treatment" in record and record.get("observed_treatment") != unit.treatment:
        raise ValueError("saved review observed_treatment does not match current unit")
    return bind_review(
        unit, raw, source_gate=gate, review_label=record["review_label"], review_reasons=tuple(record["review_reasons"]),
        reviewer_scope=record["reviewer_scope"], reviewer_kind=record.get("reviewer_kind", "agent_authored"),
        human_signed=record.get("human_signed", False), notes=record["notes"],
        aggregation_quality=record.get("aggregation_quality"), treatment_quality=record.get("treatment_quality"),
        source_binding_name=binding_name, calibration_version=calibration_version,
    )


def is_calibration_current(review: CalibrationReview, unit: KnowledgeUnit, source: bytes | Mapping[str, bytes], *, source_gate: SourceGateResult | None = None, policy_version: str = POLICY_VERSION, treatment_version: str = TREATMENT_VERSION, classifier_version: str = CLASSIFIER_VERSION, gate_version: str = GATE_VERSION, calibration_version: str = CALIBRATION_VERSION) -> bool:
    if not isinstance(review, CalibrationReview) or not isinstance(unit, KnowledgeUnit):
        raise TypeError("review and unit must be typed C3 values")
    try:
        if review.record_revision != _hash(review._revision_payload()):
            return False
        if review.unit_id != unit.unit_id or review.evidence_revision != unit.evidence_revision or review.policy_version != policy_version or review.treatment_version != treatment_version or review.calibration_version != calibration_version or unit.policy_version != policy_version or unit.treatment_version != treatment_version:
            return False
        raw = _source_bytes(unit.primary_source_path, source)
        current_hash = hashlib.sha256(raw).hexdigest()
        stored = unit.source_file_hashes.get(unit.primary_source_path)
        if _hash_record(stored).get("sha256") != current_hash or review.source_file_hashes.get(unit.primary_source_path, {}).get("sha256") != current_hash:
            return False
        current_gate = gate_knowledge_unit(unit, classifier_version=classifier_version, gate_version=gate_version, classification=classify_source(unit, classifier_version=classifier_version))
        gate = current_gate if source_gate is None else source_gate
        return gate == current_gate and review.source_class == current_gate.source_class and review.source_class_proof_revision == current_gate.source_class_proof and review.classifier_version == classifier_version and review.gate_version == gate_version and tuple(review.source_ranges) == tuple(_range_dict(item) for item in unit.source_ranges)
    except (TypeError, ValueError, KeyError):
        return False


def calibration_review_to_json(review: CalibrationReview) -> str:
    if not isinstance(review, CalibrationReview):
        raise TypeError("review must be a CalibrationReview")
    return json.dumps(review.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def calibration_review_from_json(data: str) -> CalibrationReview:
    try:
        parsed = json.loads(data)
        if not isinstance(parsed, Mapping):
            raise ValueError("review JSON must be an object")
        fields = set(CalibrationReview.__dataclass_fields__)
        if set(parsed) - fields or "source_binding_name" not in parsed:
            parsed = dict(parsed)
            parsed.setdefault("source_binding_name", None)
        if set(parsed) != fields:
            raise ValueError("calibration review has missing or unknown fields")
        return CalibrationReview(**parsed)
    except (TypeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("invalid calibration review JSON") from exc
