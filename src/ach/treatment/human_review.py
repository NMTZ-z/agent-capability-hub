"""Minimal, immutable binding contract for independent human review.

Agent-authored records are deliberately unsigned.  This module can validate a
future externally supplied human attestation, but it does not create a human
signature or provide an agent-to-human conversion operation.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

from ach.surfaces.model import _canonical_bytes, _freeze, _thaw

from .calibration import REVIEW_LABELS
from .instruction_gate import (
    CLASSIFIER_VERSION as INSTRUCTION_CLASSIFIER_VERSION,
    GATE_VERSION as INSTRUCTION_GATE_VERSION,
    InstructionClassification,
    InstructionGateResult,
    classify_instruction,
    gate_instruction,
)
from .engine import POLICY_VERSION, TREATMENT_VERSION
from .model import KnowledgeUnit, Range
from .source_gate import (
    CLASSIFIER_VERSION as SOURCE_CLASSIFIER_VERSION,
    GATE_VERSION as SOURCE_GATE_VERSION,
    SOURCE_CLASSES,
    SourceGateResult,
    gate_knowledge_unit,
)

HUMAN_REVIEW_CONTRACT_VERSION = "c3.1-human-review-1"
REVIEW_KINDS = frozenset({"agent_authored", "human_attestation", "human_review"})
_HUMAN_KINDS = frozenset({"human_attestation", "human_review"})
_FALSE_TREATMENTS = {"false_preserve": "preserve_candidate", "false_advisory": "advisory_candidate", "false_defer": "defer", "false_unknown": "unknown"}
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_LOCAL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _source_bytes(path: str, source: bytes | Mapping[str, bytes]) -> bytes:
    if isinstance(source, bytes):
        return source
    if isinstance(source, Mapping) and set(source) == {path} and isinstance(source[path], bytes):
        return source[path]
    raise ValueError("source bytes must provide exactly the unit source path")


def _range_dict(item: Range) -> dict[str, Any]:
    return {"relative_path": item.relative_path, "start_line": item.start_line, "end_line": item.end_line, "anchor": item.anchor}


def _proof(value: Any) -> str | None:
    if isinstance(value, Mapping):
        return value.get("sha256") if value.get("state") == "complete" else None
    return getattr(value, "sha256", None) if getattr(value, "state", None) == "complete" else None


def _current_bindings(
    unit: KnowledgeUnit,
    raw: bytes,
    *,
    source_classifier_version: str = SOURCE_CLASSIFIER_VERSION,
    source_gate_version: str = SOURCE_GATE_VERSION,
    instruction_classifier_version: str = INSTRUCTION_CLASSIFIER_VERSION,
    instruction_gate_version: str = INSTRUCTION_GATE_VERSION,
) -> tuple[SourceGateResult, InstructionClassification, InstructionGateResult]:
    source_gate = gate_knowledge_unit(
        unit, classifier_version=source_classifier_version, gate_version=source_gate_version
    )
    classification = classify_instruction(unit, raw, classifier_version=instruction_classifier_version)
    gate_args = {"classification": classification, "source_gate": source_gate, "classifier_version": instruction_classifier_version, "gate_version": instruction_gate_version}
    instruction_gate = gate_instruction(unit, source=raw, **gate_args)
    return source_gate, classification, instruction_gate


@dataclass(frozen=True)
class HumanReviewRecord:
    review_kind: str
    reviewer_id: str
    reviewer_role: str
    review_timestamp: str
    human_signed: bool
    review_label: str
    review_reasons: tuple[str, ...]
    unit_id: str
    unit_revision: str
    observed_treatment: str
    source_hash: str
    source_ranges: tuple[Mapping[str, Any], ...]
    source_class: str
    source_class_proof: str
    source_classifier_version: str
    source_gate_version: str
    instruction_semantics: str
    instruction_classification_revision: str
    instruction_classifier_version: str
    instruction_gate_version: str
    policy_version: str
    treatment_version: str
    review_contract_version: str
    record_revision: str

    def __post_init__(self) -> None:
        if self.review_kind not in REVIEW_KINDS:
            raise ValueError("unknown review_kind")
        for name in ("reviewer_id", "reviewer_role"):
            if not isinstance(getattr(self, name), str) or not _LOCAL_ID.fullmatch(getattr(self, name)):
                raise ValueError(f"{name} must be a local non-PII identifier")
        if not isinstance(self.review_timestamp, str) or not self.review_timestamp.strip():
            raise ValueError("review_timestamp must be non-empty")
        try:
            timestamp = datetime.fromisoformat(self.review_timestamp)
        except ValueError as exc:
            raise ValueError("review_timestamp must be ISO-8601") from exc
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("review_timestamp must include a timezone")
        if not isinstance(self.human_signed, bool):
            raise ValueError("human_signed must be boolean")
        if self.review_kind == "agent_authored" and self.human_signed:
            raise ValueError("agent-authored reviews cannot be human signed")
        if self.review_kind in _HUMAN_KINDS and not self.human_signed:
            raise ValueError("human reviews must be explicitly signed")
        if self.review_kind in _HUMAN_KINDS and {self.reviewer_id, self.reviewer_role} & {"agent", "agent_authored"}:
            raise ValueError("human reviews cannot identify the agent as reviewer")
        if self.review_label not in REVIEW_LABELS or not isinstance(self.review_reasons, (tuple, list)) or not self.review_reasons:
            raise ValueError("review label and reasons are required")
        if any(not isinstance(reason, str) or not reason.strip() for reason in self.review_reasons):
            raise ValueError("review reasons must be non-empty strings")
        if self.observed_treatment not in {"preserve_candidate", "advisory_candidate", "defer", "unknown"}:
            raise ValueError("invalid observed treatment")
        expected_treatment = _FALSE_TREATMENTS.get(self.review_label)
        if expected_treatment is not None and self.observed_treatment != expected_treatment:
            raise ValueError("review label does not match observed treatment")
        for name in ("unit_id", "source_classifier_version", "source_gate_version", "instruction_semantics", "instruction_classifier_version", "instruction_gate_version", "policy_version", "treatment_version", "review_contract_version"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"{name} must be non-empty")
        for name in ("unit_revision", "source_hash", "source_class_proof", "instruction_classification_revision", "record_revision"):
            if not isinstance(getattr(self, name), str) or not _HEX64.fullmatch(getattr(self, name)):
                raise ValueError(f"{name} must be a SHA-256")
        if self.source_class not in SOURCE_CLASSES:
            raise ValueError("unknown source class")
        if not isinstance(self.source_ranges, (tuple, list)) or not self.source_ranges:
            raise ValueError("source ranges are required")
        ranges = []
        seen = set()
        for item in self.source_ranges:
            if not isinstance(item, Mapping) or set(item) != {"relative_path", "start_line", "end_line", "anchor"}:
                raise ValueError("invalid source range")
            Range(item["relative_path"], item["start_line"], item["end_line"], item["anchor"])
            key = _canonical_bytes(dict(item))
            if key in seen:
                raise ValueError("duplicate source range")
            seen.add(key)
            ranges.append(_freeze(dict(item)))
        object.__setattr__(self, "review_reasons", tuple(self.review_reasons))
        object.__setattr__(self, "source_ranges", tuple(ranges))
        expected = _hash(self._revision_payload())
        if self.record_revision != expected:
            raise ValueError("record_revision does not match review fields")

    def _revision_payload(self) -> dict[str, Any]:
        return self.to_dict(include_revision=False)

    def to_dict(self, *, include_revision: bool = True) -> dict[str, Any]:
        names = tuple(self.__dataclass_fields__)
        data = {name: getattr(self, name) for name in names if name != "record_revision"}
        data["review_reasons"] = list(self.review_reasons)
        data["source_ranges"] = [_thaw(item) for item in self.source_ranges]
        if include_revision:
            data["record_revision"] = self.record_revision
        return data


def bind_agent_review(
    unit: KnowledgeUnit,
    source: bytes | Mapping[str, bytes],
    *,
    review_label: str,
    review_reasons: tuple[str, ...] | list[str],
    reviewer_id: str = "agent",
    reviewer_role: str = "agent",
    review_timestamp: str,
    source_gate: SourceGateResult | None = None,
    instruction_classification: InstructionClassification | None = None,
    instruction_gate: InstructionGateResult | None = None,
) -> HumanReviewRecord:
    """Bind an agent-authored draft; its ``human_signed`` is always false."""
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    raw = _source_bytes(unit.primary_source_path, source)
    expected_hash = hashlib.sha256(raw).hexdigest()
    if _proof(unit.source_file_hashes.get(unit.primary_source_path)) != expected_hash:
        raise ValueError("source bytes do not match the current unit source hash")
    source_result, classification, gate_result = _current_bindings(unit, raw)
    if source_gate is not None and source_gate != source_result:
        raise ValueError("source gate is not derived from current unit")
    if instruction_classification is not None and instruction_classification != classification:
        raise ValueError("instruction classification is not derived from current source")
    if instruction_gate is not None and instruction_gate != gate_result:
        raise ValueError("instruction gate is not derived from current source")
    expected_treatment = _FALSE_TREATMENTS.get(review_label)
    if expected_treatment is not None and unit.treatment != expected_treatment:
        raise ValueError("review label does not match observed treatment")
    payload = {
        "review_kind": "agent_authored", "reviewer_id": reviewer_id, "reviewer_role": reviewer_role,
        "review_timestamp": review_timestamp, "human_signed": False, "review_label": review_label,
        "review_reasons": list(review_reasons), "unit_id": unit.unit_id, "unit_revision": unit.evidence_revision,
        "observed_treatment": unit.treatment, "source_hash": expected_hash,
        "source_ranges": [_range_dict(item) for item in unit.source_ranges], "source_class": source_result.source_class,
        "source_class_proof": source_result.source_class_proof, "source_classifier_version": source_result.classifier_version,
        "source_gate_version": source_result.gate_version, "instruction_semantics": classification.instruction_semantics,
        "instruction_classification_revision": classification.classification_revision,
        "instruction_classifier_version": classification.classifier_version, "instruction_gate_version": gate_result.gate_version,
        "policy_version": unit.policy_version, "treatment_version": unit.treatment_version,
        "review_contract_version": HUMAN_REVIEW_CONTRACT_VERSION,
    }
    return HumanReviewRecord(**payload, record_revision=_hash(payload))


def bind_human_review(
    unit: KnowledgeUnit,
    source: bytes | Mapping[str, bytes],
    *,
    review_label: str,
    review_reasons: tuple[str, ...] | list[str],
    reviewer_id: str,
    reviewer_role: str,
    review_timestamp: str,
    source_gate: SourceGateResult | None = None,
    instruction_classification: InstructionClassification | None = None,
    instruction_gate: InstructionGateResult | None = None,
) -> HumanReviewRecord:
    """Construct a signed human record from current evidence and a decision.

    The signed record is independently derived from ``unit`` and ``source``.
    It never accepts or mutates an agent-authored record, which keeps the
    human attestation boundary explicit.
    """
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    raw = _source_bytes(unit.primary_source_path, source)
    expected_hash = hashlib.sha256(raw).hexdigest()
    if _proof(unit.source_file_hashes.get(unit.primary_source_path)) != expected_hash:
        raise ValueError("source bytes do not match the current unit source hash")
    source_result, classification, gate_result = _current_bindings(unit, raw)
    if source_gate is not None and source_gate != source_result:
        raise ValueError("source gate is not derived from current unit")
    if instruction_classification is not None and instruction_classification != classification:
        raise ValueError("instruction classification is not derived from current source")
    if instruction_gate is not None and instruction_gate != gate_result:
        raise ValueError("instruction gate is not derived from current source")
    expected_treatment = _FALSE_TREATMENTS.get(review_label)
    if expected_treatment is not None and unit.treatment != expected_treatment:
        raise ValueError("review label does not match observed treatment")
    payload = {
        "review_kind": "human_review", "reviewer_id": reviewer_id, "reviewer_role": reviewer_role,
        "review_timestamp": review_timestamp, "human_signed": True, "review_label": review_label,
        "review_reasons": list(review_reasons), "unit_id": unit.unit_id, "unit_revision": unit.evidence_revision,
        "observed_treatment": unit.treatment, "source_hash": expected_hash,
        "source_ranges": [_range_dict(item) for item in unit.source_ranges], "source_class": source_result.source_class,
        "source_class_proof": source_result.source_class_proof, "source_classifier_version": source_result.classifier_version,
        "source_gate_version": source_result.gate_version, "instruction_semantics": classification.instruction_semantics,
        "instruction_classification_revision": classification.classification_revision,
        "instruction_classifier_version": classification.classifier_version, "instruction_gate_version": gate_result.gate_version,
        "policy_version": unit.policy_version, "treatment_version": unit.treatment_version,
        "review_contract_version": HUMAN_REVIEW_CONTRACT_VERSION,
    }
    return HumanReviewRecord(**payload, record_revision=_hash(payload))


def human_review_to_json(review: HumanReviewRecord) -> str:
    if not isinstance(review, HumanReviewRecord):
        raise TypeError("review must be a HumanReviewRecord")
    return json.dumps(review.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def human_review_from_json(data: str) -> HumanReviewRecord:
    try:
        parsed = json.loads(data)
        fields = set(HumanReviewRecord.__dataclass_fields__)
        if not isinstance(parsed, Mapping) or set(parsed) != fields:
            raise ValueError("human review JSON has missing or unknown fields")
        return HumanReviewRecord(**parsed)
    except (TypeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("invalid human review JSON") from exc


def _coerce_review(value: HumanReviewRecord | Mapping[str, Any] | str) -> HumanReviewRecord:
    if isinstance(value, HumanReviewRecord):
        return value
    if isinstance(value, str):
        return human_review_from_json(value)
    if isinstance(value, Mapping):
        if set(value) != set(HumanReviewRecord.__dataclass_fields__):
            raise ValueError("human review has missing or unknown fields")
        return HumanReviewRecord(**value)
    raise TypeError("review must be a HumanReviewRecord, mapping, or JSON")


def is_human_review_current(
    review: HumanReviewRecord | Mapping[str, Any] | str,
    unit: KnowledgeUnit,
    source: bytes | Mapping[str, bytes],
    *,
    source_gate: SourceGateResult | None = None,
    instruction_classification: InstructionClassification | None = None,
    instruction_gate: InstructionGateResult | None = None,
    source_classifier_version: str = SOURCE_CLASSIFIER_VERSION,
    source_gate_version: str = SOURCE_GATE_VERSION,
    instruction_classifier_version: str = INSTRUCTION_CLASSIFIER_VERSION,
    instruction_gate_version: str = INSTRUCTION_GATE_VERSION,
    policy_version: str = POLICY_VERSION,
    treatment_version: str = TREATMENT_VERSION,
    review_contract_version: str = HUMAN_REVIEW_CONTRACT_VERSION,
) -> bool:
    try:
        record = _coerce_review(review)
        if not isinstance(unit, KnowledgeUnit) or record.review_contract_version != review_contract_version:
            return False
        if unit.policy_version != policy_version or unit.treatment_version != treatment_version:
            return False
        raw = _source_bytes(unit.primary_source_path, source)
        current_hash = hashlib.sha256(raw).hexdigest()
        if _proof(unit.source_file_hashes.get(unit.primary_source_path)) != current_hash:
            return False
        source_result, classification, gate_result = _current_bindings(
            unit, raw, source_classifier_version=source_classifier_version, source_gate_version=source_gate_version,
            instruction_classifier_version=instruction_classifier_version, instruction_gate_version=instruction_gate_version,
        )
        if source_gate is not None and source_gate != source_result:
            return False
        if instruction_classification is not None and instruction_classification != classification:
            return False
        if instruction_gate is not None and instruction_gate != gate_result:
            return False
        expected = {
            "unit_id": unit.unit_id, "unit_revision": unit.evidence_revision, "observed_treatment": unit.treatment,
            "source_hash": current_hash, "source_ranges": [_range_dict(item) for item in unit.source_ranges],
            "source_class": source_result.source_class, "source_class_proof": source_result.source_class_proof,
            "source_classifier_version": source_result.classifier_version, "source_gate_version": source_result.gate_version,
            "instruction_semantics": classification.instruction_semantics,
            "instruction_classification_revision": classification.classification_revision,
            "instruction_classifier_version": classification.classifier_version,
            "instruction_gate_version": gate_result.gate_version, "policy_version": policy_version,
            "treatment_version": treatment_version,
        }
        return all(record.to_dict(include_revision=False).get(name) == value for name, value in expected.items()) and record.record_revision == _hash(record._revision_payload())
    except (TypeError, ValueError, KeyError):
        return False


def accepts_signed_human_review(review: HumanReviewRecord | Mapping[str, Any] | str, unit: KnowledgeUnit, source: bytes | Mapping[str, bytes], **kwargs: Any) -> bool:
    """Validate current external metadata; callers must authenticate human identity separately."""
    try:
        record = _coerce_review(review)
    except (TypeError, ValueError):
        return False
    return record.review_kind in _HUMAN_KINDS and record.human_signed and is_human_review_current(record, unit, source, **kwargs)


def import_human_attestation(
    record: HumanReviewRecord | Mapping[str, Any] | str,
    unit: KnowledgeUnit,
    source: bytes | Mapping[str, bytes],
    **kwargs: Any,
) -> HumanReviewRecord:
    """Validate a future external human artifact without signing or mutating it."""
    result = _coerce_review(record)
    if result.review_kind != "human_attestation" or not result.human_signed:
        raise ValueError("external artifact must declare a human attestation")
    if not is_human_review_current(result, unit, source, **kwargs):
        raise ValueError("human review binding is stale or invalid")
    return result
