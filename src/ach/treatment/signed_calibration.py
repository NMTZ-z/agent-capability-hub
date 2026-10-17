"""Externally supplied owner decisions bound to an immutable C3.1 packet.

The caller is responsible for obtaining a real owner's decisions.  This
module only validates those decisions and binds them to the current unit and
source evidence; it cannot turn an agent draft into a human signature.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from ach.surfaces.model import _canonical_bytes, _freeze, _thaw

from .calibration import REVIEW_LABELS
from .engine import POLICY_VERSION, TREATMENT_VERSION
from .human_review import (
    HUMAN_REVIEW_CONTRACT_VERSION,
    HumanReviewRecord,
    bind_agent_review,
    bind_human_review,
    is_human_review_current,
)
from .model import KnowledgeUnit, Range
from .instruction_gate import (
    INSTRUCTION_BLOCK,
    INSTRUCTION_PASS,
    INSTRUCTION_SEMANTICS,
    InstructionClassification,
    InstructionGateResult,
    classify_instruction,
    gate_instruction,
)
from .source_gate import (
    SOURCE_CLASSES,
    SourceClassification,
    SourceGateResult,
    classify_source,
    gate_knowledge_unit,
)

SIGNED_CALIBRATION_SCHEMA = "c3.1-signed-calibration-1"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_LOCAL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PACKET_FIELDS = frozenset({"generated_at", "human_signed", "item_count", "items", "packet_id", "review_contract", "review_status", "schema_version"})
_ITEM_FIELDS = frozenset({"agent_calibration_label", "agent_calibration_reasons", "agent_draft", "human_signed", "instruction_prediction", "item_revision", "package", "relative_path", "review_question", "source_class", "source_ranges", "summary", "treatment", "unit_id"})


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _range_dict(item: Range) -> dict[str, Any]:
    return {"relative_path": item.relative_path, "start_line": item.start_line, "end_line": item.end_line, "anchor": item.anchor}


def _source_bytes(unit: KnowledgeUnit, current_raw: bytes | Mapping[str, bytes]) -> bytes:
    if isinstance(current_raw, bytes):
        return current_raw
    if not isinstance(current_raw, Mapping):
        raise ValueError("current_raw must be bytes or a mapping")
    value = current_raw.get(unit.unit_id)
    if isinstance(value, bytes):
        return value
    raise ValueError("current_raw does not contain the unit source")


def _units_by_id(current_units: Sequence[KnowledgeUnit] | Mapping[str, KnowledgeUnit]) -> dict[str, KnowledgeUnit]:
    values = current_units.values() if isinstance(current_units, Mapping) else current_units
    result = {}
    for unit in values:
        if not isinstance(unit, KnowledgeUnit):
            raise TypeError("current_units must contain KnowledgeUnit values")
        if unit.unit_id in result:
            raise ValueError("duplicate current unit")
        result[unit.unit_id] = unit
    return result


def _timestamp(value: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("review_timestamp must be non-empty")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("review_timestamp must be ISO-8601") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("review_timestamp must include a timezone")


def _decision_fields(value: Any) -> tuple[int, str, str, str, tuple[str, ...], str, str, bool, str]:
    if not isinstance(value, OwnerDecision):
        raise TypeError("decisions must contain OwnerDecision values")
    if isinstance(value.index, bool) or not isinstance(value.index, int) or value.index < 1:
        raise ValueError("decision index must be a positive integer")
    if not _HEX64.fullmatch(value.item_revision or "") or not isinstance(value.unit_id, str) or not value.unit_id:
        raise ValueError("decision item_revision and unit_id are required")
    if value.human_label not in REVIEW_LABELS:
        raise ValueError("unknown human calibration label")
    reasons = tuple(value.reasons)
    if not reasons or any(not isinstance(reason, str) or not reason.strip() for reason in reasons):
        raise ValueError("decision reasons are required")
    if not _LOCAL_ID.fullmatch(value.reviewer_id or "") or value.reviewer_role != "owner":
        raise ValueError("decision must identify the owner without PII")
    if value.reviewer_id not in {"owner", "local_owner", "local-owner"}:
        raise ValueError("decision reviewer_id must be owner or a local owner id")
    if value.human_signed is not True:
        raise ValueError("owner decisions must explicitly set human_signed=true")
    _timestamp(value.review_timestamp)
    return (value.index, value.item_revision, value.unit_id, value.human_label, reasons, value.reviewer_id, value.reviewer_role, value.human_signed, value.review_timestamp)


@dataclass(frozen=True)
class OwnerDecision:
    index: int
    item_revision: str
    unit_id: str
    human_label: str
    reasons: tuple[str, ...]
    reviewer_id: str
    reviewer_role: str
    human_signed: bool
    review_timestamp: str

    def __post_init__(self) -> None:
        _decision_fields(self)
        object.__setattr__(self, "reasons", tuple(self.reasons))

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "item_revision": self.item_revision, "unit_id": self.unit_id, "human_label": self.human_label, "reasons": list(self.reasons), "reviewer_id": self.reviewer_id, "reviewer_role": self.reviewer_role, "human_signed": self.human_signed, "review_timestamp": self.review_timestamp}


@dataclass(frozen=True)
class SignedReviewItem:
    packet_id: str
    review_kind: str
    item_revision: str
    index: int
    unit_id: str
    unit_revision: str
    source_hash: str
    source_ranges: tuple[Mapping[str, Any], ...]
    source_class: str
    source_class_proof: str
    instruction_classification_revision: str
    instruction_semantics: str
    human_label: str
    human_reasons: tuple[str, ...]
    human_signed: bool
    reviewer_role: str
    reviewer_id: str
    review_timestamp: str
    policy_version: str
    treatment_version: str
    source_classifier_version: str
    source_gate_version: str
    instruction_classifier_version: str
    instruction_gate_version: str
    review_contract_version: str
    observed_treatment: str
    source_gate: str
    instruction_gate: str
    effective_eligibility: str
    all_versions: Mapping[str, str]
    inner_human_record_revision: str
    binding_revision: str

    def __post_init__(self) -> None:
        for name in ("packet_id", "item_revision", "unit_revision", "source_hash", "source_class_proof", "instruction_classification_revision", "inner_human_record_revision", "binding_revision"):
            if not _HEX64.fullmatch(getattr(self, name) or ""):
                raise ValueError(f"{name} must be a SHA-256")
        if isinstance(self.index, bool) or not isinstance(self.index, int) or self.index < 1:
            raise ValueError("index must be a positive integer")
        if self.review_kind != "human_review" or self.human_label not in REVIEW_LABELS or self.human_signed is not True or self.reviewer_role != "owner" or self.reviewer_id not in {"owner", "local_owner", "local-owner"}:
            raise ValueError("invalid signed owner fields")
        _timestamp(self.review_timestamp)
        if not isinstance(self.human_reasons, (tuple, list)) or not self.human_reasons or any(not isinstance(v, str) or not v.strip() for v in self.human_reasons):
            raise ValueError("human reasons are required")
        if self.observed_treatment not in {"preserve_candidate", "advisory_candidate", "defer", "unknown"}:
            raise ValueError("invalid observed treatment")
        if self.source_gate not in {"pass_through", "review_required"} or self.instruction_gate not in {"pass_through", "blocked", "review_required"} or self.effective_eligibility not in {"eligible_for_automatic_preserve", "blocked_from_automatic_preserve", "not_preserve_candidate"}:
            raise ValueError("invalid signed gate fields")
        expected_versions = {
            "policy_version": self.policy_version,
            "treatment_version": self.treatment_version,
            "source_classifier_version": self.source_classifier_version,
            "source_gate_version": self.source_gate_version,
            "instruction_classifier_version": self.instruction_classifier_version,
            "instruction_gate_version": self.instruction_gate_version,
            "review_contract_version": self.review_contract_version,
        }
        if not isinstance(self.all_versions, Mapping) or dict(self.all_versions) != expected_versions:
            raise ValueError("all_versions must contain non-empty version strings")
        if not isinstance(self.source_ranges, (tuple, list)) or not self.source_ranges:
            raise ValueError("source ranges are required")
        frozen_ranges = []
        for value in self.source_ranges:
            if not isinstance(value, Mapping) or set(value) != {"relative_path", "start_line", "end_line", "anchor"}:
                raise ValueError("invalid source range")
            Range(value["relative_path"], value["start_line"], value["end_line"], value["anchor"])
            frozen_ranges.append(_freeze(dict(value)))
        if self.source_class not in SOURCE_CLASSES or self.instruction_semantics not in INSTRUCTION_SEMANTICS or self.review_contract_version != HUMAN_REVIEW_CONTRACT_VERSION:
            raise ValueError("invalid signed source or instruction enum")
        for name in ("unit_id", "source_class", "instruction_semantics", "reviewer_role", "reviewer_id", "policy_version", "treatment_version", "source_classifier_version", "source_gate_version", "instruction_classifier_version", "instruction_gate_version", "review_contract_version"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"{name} must be non-empty")
        expected_source_gate = "pass_through" if self.source_class == "primary_body" else "review_required"
        expected_instruction_gate = (
            "pass_through" if self.instruction_semantics in INSTRUCTION_PASS
            else "blocked" if self.instruction_semantics in INSTRUCTION_BLOCK
            else "review_required"
        )
        if self.source_gate != expected_source_gate:
            raise ValueError("source class and gate do not match")
        if self.instruction_gate != expected_instruction_gate:
            raise ValueError("instruction semantics and gate do not match")
        expected_eligibility = (
            "not_preserve_candidate" if self.observed_treatment != "preserve_candidate"
            else "eligible_for_automatic_preserve"
            if self.source_gate == "pass_through" and self.instruction_gate == "pass_through"
            else "blocked_from_automatic_preserve"
        )
        if self.effective_eligibility != expected_eligibility:
            raise ValueError("treatment and gates do not match effective eligibility")
        object.__setattr__(self, "source_ranges", tuple(frozen_ranges))
        object.__setattr__(self, "human_reasons", tuple(self.human_reasons))
        if self.binding_revision != _hash(self._binding_payload()):
            raise ValueError("binding_revision does not match signed fields")

    def _binding_payload(self) -> dict[str, Any]:
        return self.to_dict(include_binding_revision=False)

    def to_dict(self, *, include_binding_revision: bool = True) -> dict[str, Any]:
        data = {name: getattr(self, name) for name in self.__dataclass_fields__ if name != "binding_revision"}
        data["source_ranges"] = [_thaw(value) for value in self.source_ranges]
        data["human_reasons"] = list(self.human_reasons)
        if include_binding_revision:
            data["binding_revision"] = self.binding_revision
        return data


@dataclass(frozen=True)
class SignedCalibration:
    packet_id: str
    review_contract: str
    schema_version: str
    items: tuple[SignedReviewItem, ...]
    artifact_revision: str
    original_packet_sha256: str = ""
    original_packet_revision: str = ""
    item_count: int = 0
    human_signed: bool = True
    review_kind: str = "human_review"
    reviewer_id: str = "owner"
    reviewer_role: str = "owner"
    review_timestamp: str = ""
    timestamp_kind: str = "binding_recorded_at"
    status: str = "signed"

    def __post_init__(self) -> None:
        if not _HEX64.fullmatch(self.packet_id or "") or self.review_contract != HUMAN_REVIEW_CONTRACT_VERSION or self.schema_version != SIGNED_CALIBRATION_SCHEMA:
            raise ValueError("invalid signed calibration identity")
        items = tuple(self.items)
        if not items or any(not isinstance(item, SignedReviewItem) for item in items):
            raise ValueError("signed calibration items are required")
        if tuple(item.index for item in items) != tuple(range(1, len(items) + 1)) or len({item.item_revision for item in items}) != len(items) or len({item.unit_id for item in items}) != len(items):
            raise ValueError("signed calibration item order is invalid")
        if any(item.packet_id != self.packet_id for item in items):
            raise ValueError("signed item packet mismatch")
        if isinstance(self.item_count, bool) or not isinstance(self.item_count, int) or self.item_count != len(items) or self.human_signed is not True or self.review_kind != "human_review" or self.reviewer_role != "owner" or self.reviewer_id not in {"owner", "local_owner", "local-owner"} or self.status != "signed":
            raise ValueError("invalid signed calibration metadata")
        if not _HEX64.fullmatch(self.original_packet_sha256 or ""):
            raise ValueError("original_packet_sha256 must be a SHA-256")
        if not _HEX64.fullmatch(self.original_packet_revision or "") or self.original_packet_revision != self.packet_id:
            raise ValueError("original_packet_revision must be a SHA-256")
        if self.timestamp_kind != "binding_recorded_at":
            raise ValueError("timestamp_kind must identify binding_recorded_at")
        if self.review_timestamp:
            _timestamp(self.review_timestamp)
        for item in items:
            if (
                item.review_kind != self.review_kind
                or item.reviewer_id != self.reviewer_id
                or item.reviewer_role != self.reviewer_role
                or item.review_timestamp != self.review_timestamp
                or item.human_signed != self.human_signed
            ):
                raise ValueError("signed item metadata disagrees with calibration metadata")
        object.__setattr__(self, "items", items)
        if self.artifact_revision != _hash(self._artifact_payload()):
            raise ValueError("artifact_revision does not match signed calibration")

    def _artifact_payload(self) -> dict[str, Any]:
        return {
            "packet_id": self.packet_id, "review_contract": self.review_contract, "schema_version": self.schema_version,
            "items": [item.to_dict() for item in self.items], "original_packet_sha256": self.original_packet_sha256,
            "original_packet_revision": self.original_packet_revision, "item_count": self.item_count,
            "human_signed": self.human_signed, "review_kind": self.review_kind, "reviewer_id": self.reviewer_id,
            "reviewer_role": self.reviewer_role, "review_timestamp": self.review_timestamp, "status": self.status,
            "timestamp_kind": self.timestamp_kind,
        }

    def to_dict(self) -> dict[str, Any]:
        return self._artifact_payload() | {"artifact_revision": self.artifact_revision}


def _coerce_packet(packet: Mapping[str, Any] | str) -> Mapping[str, Any]:
    try:
        value = json.loads(packet) if isinstance(packet, str) else packet
    except json.JSONDecodeError as exc:
        raise ValueError("invalid packet JSON") from exc
    if not isinstance(value, Mapping) or set(value) != _PACKET_FIELDS:
        raise ValueError("packet has missing or unknown fields")
    if value.get("human_signed") is not False or value.get("review_status") != "pending_human_review" or value.get("review_contract") != HUMAN_REVIEW_CONTRACT_VERSION or value.get("schema_version") != "c3.1-human-review-packet-1":
        raise ValueError("packet is already signed or changed")
    _timestamp(value.get("generated_at"))
    if isinstance(value.get("item_count"), bool) or not isinstance(value.get("item_count"), int) or value["item_count"] != len(value.get("items", ())):
        raise ValueError("packet item_count does not match items")
    if value.get("packet_id") != _hash({key: value[key] for key in value if key != "packet_id"}):
        raise ValueError("packet_id does not match immutable packet payload")
    unit_ids = [item.get("unit_id") if isinstance(item, Mapping) else None for item in value["items"]]
    if any(not isinstance(unit_id, str) or not unit_id for unit_id in unit_ids) or len(set(unit_ids)) != len(unit_ids):
        raise ValueError("packet contains duplicate or invalid unit IDs")
    for number, item in enumerate(value["items"], 1):
        if not isinstance(item, Mapping) or set(item) != _ITEM_FIELDS:
            raise ValueError("packet item has missing or unknown fields")
        if item.get("human_signed") is not False or item.get("item_revision") != _hash({key: item[key] for key in item if key != "item_revision"}):
            raise ValueError("packet item is changed or signed")
        draft = item.get("agent_draft")
        if not isinstance(draft, Mapping) or draft.get("human_signed") is not False or draft.get("review_kind") != "agent_authored":
            raise ValueError("packet agent draft is signed or changed")
        if item.get("unit_id") != draft.get("unit_id") or item.get("treatment") != draft.get("observed_treatment") or item.get("agent_calibration_label") != draft.get("review_label"):
            raise ValueError("packet item and agent draft disagree")
        if number < 1:
            raise ValueError("invalid packet item index")
    return value


def _current_gates(
    unit: KnowledgeUnit, raw: bytes
) -> tuple[SourceGateResult, InstructionClassification, InstructionGateResult]:
    """Recompute the public C3 gates from the current Unit and source bytes."""
    source_classification = classify_source(unit)
    source_gate = gate_knowledge_unit(unit, classification=source_classification)
    instruction_classification = classify_instruction(unit, raw)
    instruction_gate = gate_instruction(
        unit,
        source=raw,
        classification=instruction_classification,
        source_gate=source_gate,
    )
    return source_gate, instruction_classification, instruction_gate


def _owner_record(
    unit: KnowledgeUnit,
    raw: bytes,
    decision: OwnerDecision,
    source_gate: SourceGateResult,
    instruction_classification: InstructionClassification,
    instruction_gate: InstructionGateResult,
) -> HumanReviewRecord:
    _decision_fields(decision)
    return bind_human_review(
        unit, raw, review_label=decision.human_label, review_reasons=decision.reasons,
        reviewer_id=decision.reviewer_id, reviewer_role=decision.reviewer_role,
        review_timestamp=decision.review_timestamp,
        source_gate=source_gate,
        instruction_classification=instruction_classification,
        instruction_gate=instruction_gate,
    )


def _signed_item(
    packet_id: str,
    index: int,
    item_revision: str,
    draft: HumanReviewRecord,
    record: HumanReviewRecord,
    source_gate: SourceGateResult,
    instruction_gate: InstructionGateResult,
) -> SignedReviewItem:
    """Build an item from the actual public gate results for this binding."""
    if (
        source_gate.unit_id != record.unit_id
        or source_gate.unit_revision != record.unit_revision
        or source_gate.treatment != record.observed_treatment
        or instruction_gate.unit_id != record.unit_id
        or instruction_gate.unit_revision != record.unit_revision
        or instruction_gate.treatment != record.observed_treatment
        or instruction_gate.source_gate != source_gate.source_gate
        or instruction_gate.source_class != source_gate.source_class
        or instruction_gate.source_class_proof != source_gate.source_class_proof
    ):
        raise ValueError("signed item gates are not derived from the current review binding")
    payload = {
        "packet_id": packet_id, "review_kind": "human_review", "item_revision": item_revision, "index": index, "unit_id": record.unit_id,
        "unit_revision": record.unit_revision, "source_hash": record.source_hash, "source_ranges": [_thaw(value) for value in record.source_ranges],
        "source_class": source_gate.source_class, "source_class_proof": source_gate.source_class_proof,
        "instruction_classification_revision": instruction_gate.instruction_classification_revision, "instruction_semantics": instruction_gate.instruction_semantics,
        "human_label": record.review_label, "human_reasons": list(record.review_reasons), "human_signed": record.human_signed,
        "reviewer_role": record.reviewer_role, "reviewer_id": record.reviewer_id, "review_timestamp": record.review_timestamp,
        "policy_version": record.policy_version, "treatment_version": record.treatment_version,
        "source_classifier_version": source_gate.classifier_version, "source_gate_version": source_gate.gate_version,
        "instruction_classifier_version": instruction_gate.classifier_version, "instruction_gate_version": instruction_gate.gate_version,
        "review_contract_version": record.review_contract_version, "observed_treatment": record.observed_treatment,
        "inner_human_record_revision": record.record_revision,
    }
    payload.update({
        "source_gate": source_gate.source_gate,
        "instruction_gate": instruction_gate.instruction_gate,
        "effective_eligibility": instruction_gate.effective_eligibility,
        "all_versions": {
            "policy_version": record.policy_version, "treatment_version": record.treatment_version,
            "source_classifier_version": source_gate.classifier_version, "source_gate_version": source_gate.gate_version,
            "instruction_classifier_version": instruction_gate.classifier_version, "instruction_gate_version": instruction_gate.gate_version,
            "review_contract_version": record.review_contract_version,
        },
    })
    payload["binding_revision"] = _hash({key: value for key, value in payload.items()})
    return SignedReviewItem(**payload)


def bind_signed_calibration(
    packet: Mapping[str, Any] | str,
    decisions: Sequence[OwnerDecision],
    current_units: Sequence[KnowledgeUnit] | Mapping[str, KnowledgeUnit],
    current_raw: bytes | Mapping[str, bytes],
    *,
    expected_packet_id: str | None = None,
    original_packet_sha256: str = "",
    original_packet_revision: str = "",
    timestamp_kind: str = "binding_recorded_at",
) -> SignedCalibration:
    """Bind externally verified owner decisions to the packet's current units."""
    packet_value = _coerce_packet(packet)
    if expected_packet_id is not None and packet_value["packet_id"] != expected_packet_id:
        raise ValueError("packet_id is not the expected immutable packet")
    if not isinstance(decisions, Sequence) or isinstance(decisions, (str, bytes)):
        raise TypeError("decisions must be a sequence")
    if len(decisions) != packet_value["item_count"]:
        raise ValueError("decision count does not match packet")
    parsed_decisions = []
    for decision in decisions:
        if isinstance(decision, Mapping):
            if set(decision) != {"index", "item_revision", "unit_id", "human_label", "reasons", "reviewer_id", "reviewer_role", "human_signed", "review_timestamp"}:
                raise ValueError("decision has missing or unknown fields")
            decision = OwnerDecision(**decision)
        parsed_decisions.append(decision)
    decisions = tuple(parsed_decisions)
    parsed = [_decision_fields(decision) for decision in decisions]
    if tuple(value[0] for value in parsed) != tuple(range(1, len(parsed) + 1)) or len({value[1] for value in parsed}) != len(parsed):
        raise ValueError("decision indices or item revisions are duplicate or missing")
    units = _units_by_id(current_units)
    result = []
    for index, (item, decision) in enumerate(zip(packet_value["items"], decisions), 1):
        fields = _decision_fields(decision)
        if fields[0] != index or fields[1] != item["item_revision"] or fields[2] != item["unit_id"]:
            raise ValueError("owner decision does not confirm the current packet item")
        unit = units.get(item["unit_id"])
        if unit is None:
            raise ValueError("current units are missing a packet item")
        raw = _source_bytes(unit, current_raw)
        draft = bind_agent_review(unit, raw, review_label=item["agent_calibration_label"], review_reasons=tuple(item["agent_calibration_reasons"]), review_timestamp=packet_value["generated_at"])
        if draft.to_dict() != dict(item["agent_draft"]):
            raise ValueError("packet agent draft is stale for current unit")
        source_gate, instruction_classification, instruction_gate = _current_gates(unit, raw)
        record = _owner_record(unit, raw, decision, source_gate, instruction_classification, instruction_gate)
        if not is_human_review_current(record, unit, raw):
            raise ValueError("owner review binding is stale")
        result.append(_signed_item(packet_value["packet_id"], index, item["item_revision"], draft, record, source_gate, instruction_gate))
    timestamp = decisions[0].review_timestamp
    payload = {
        "packet_id": packet_value["packet_id"], "review_contract": packet_value["review_contract"],
        "schema_version": SIGNED_CALIBRATION_SCHEMA, "items": [item.to_dict() for item in result],
        "original_packet_sha256": original_packet_sha256, "original_packet_revision": original_packet_revision,
        "item_count": len(result), "human_signed": True, "review_kind": "human_review",
        "reviewer_id": decisions[0].reviewer_id, "reviewer_role": decisions[0].reviewer_role,
        "review_timestamp": timestamp, "timestamp_kind": timestamp_kind, "status": "signed",
    }
    return SignedCalibration(
        packet_value["packet_id"], packet_value["review_contract"], SIGNED_CALIBRATION_SCHEMA,
        tuple(result), _hash(payload), original_packet_sha256, original_packet_revision, len(result), True,
        "human_review", decisions[0].reviewer_id, decisions[0].reviewer_role, timestamp, timestamp_kind, "signed",
    )


def signed_calibration_acceptance(packet: Mapping[str, Any] | str, artifact: SignedCalibration, current_units: Sequence[KnowledgeUnit] | Mapping[str, KnowledgeUnit], current_raw: bytes | Mapping[str, bytes]) -> dict[str, Any]:
    """Recheck every signed item against current evidence and packet labels."""
    try:
        packet_value = _coerce_packet(packet)
        units = _units_by_id(current_units)
    except (TypeError, ValueError):
        return {"signed_count": 0, "expected_item_count": 0, "current": 0, "stale": 0, "agreement": 0, "disagreement": 0, "needs_split": 0, "accepted": False}
    if not isinstance(artifact, SignedCalibration):
        return {"signed_count": 0, "expected_item_count": packet_value["item_count"], "current": 0, "stale": 0, "agreement": 0, "disagreement": 0, "needs_split": 0, "accepted": False}
    if artifact.packet_id != packet_value["packet_id"]:
        return {"signed_count": len(artifact.items), "expected_item_count": packet_value["item_count"], "current": 0, "stale": len(artifact.items), "agreement": 0, "disagreement": 0, "needs_split": 0, "accepted": False}
    current = stale = agreement = disagreement = needs_split = 0
    for item in artifact.items:
        packet_item = packet_value["items"][item.index - 1] if item.index <= len(packet_value["items"]) else None
        valid = packet_item is not None and packet_item["item_revision"] == item.item_revision and packet_item["unit_id"] == item.unit_id
        if valid:
            unit = units.get(item.unit_id)
            if unit is not None:
                try:
                    raw = _source_bytes(unit, current_raw)
                    draft = bind_agent_review(unit, raw, review_label=packet_item["agent_calibration_label"], review_reasons=tuple(packet_item["agent_calibration_reasons"]), review_timestamp=packet_value["generated_at"])
                    source_gate, instruction_classification, instruction_gate = _current_gates(unit, raw)
                    record = _owner_record(unit, raw, OwnerDecision(item.index, item.item_revision, item.unit_id, item.human_label, item.human_reasons, item.reviewer_id, item.reviewer_role, item.human_signed, item.review_timestamp), source_gate, instruction_classification, instruction_gate)
                    expected_item = _signed_item(packet_value["packet_id"], item.index, packet_item["item_revision"], draft, record, source_gate, instruction_gate)
                    valid = is_human_review_current(record, unit, raw) and item == expected_item
                except (TypeError, ValueError, KeyError):
                    valid = False
        if valid:
            current += 1
            if item.human_label == packet_item["agent_calibration_label"]:
                agreement += 1
            else:
                disagreement += 1
            if item.human_label == "needs_split":
                needs_split += 1
        else:
            stale += 1
    expected = packet_value["item_count"]
    return {"signed_count": len(artifact.items), "expected_item_count": expected, "current": current, "stale": stale, "agreement": agreement, "disagreement": disagreement, "needs_split": needs_split, "accepted": len(artifact.items) == expected and current == expected and stale == 0}


def signed_calibration_to_json(value: SignedCalibration) -> str:
    if not isinstance(value, SignedCalibration):
        raise TypeError("value must be a SignedCalibration")
    return json.dumps(value.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def signed_calibration_from_json(data: str) -> SignedCalibration:
    try:
        parsed = json.loads(data)
        fields = set(SignedCalibration.__dataclass_fields__)
        if not isinstance(parsed, Mapping) or set(parsed) != fields or not isinstance(parsed["items"], list):
            raise ValueError("signed calibration JSON has missing or unknown fields")
        item_fields = set(SignedReviewItem.__dataclass_fields__)
        items = []
        for raw_item in parsed["items"]:
            if not isinstance(raw_item, Mapping) or set(raw_item) != item_fields:
                raise ValueError("signed item JSON has missing or unknown fields")
            items.append(SignedReviewItem(**raw_item))
        return SignedCalibration(
            parsed["packet_id"], parsed["review_contract"], parsed["schema_version"], tuple(items), parsed["artifact_revision"],
            parsed["original_packet_sha256"], parsed["original_packet_revision"], parsed["item_count"], parsed["human_signed"],
            parsed["review_kind"], parsed["reviewer_id"], parsed["reviewer_role"], parsed["review_timestamp"], parsed["timestamp_kind"], parsed["status"],
        )
    except (TypeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("invalid signed calibration JSON") from exc
