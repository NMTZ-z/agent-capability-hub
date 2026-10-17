"""Human calibration qualification layered over the existing machine gates.

This module is deliberately an adapter, not a new gate.  The C3.1 signed
calibration and C4.2-A owner binding keep their original wire contracts and
are validated independently before their decisions are combined here.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Sequence

from ach.surfaces.model import _canonical_bytes

from .calibration_trust import (
    _require_calibration_root,
    CURRENT_TRUST_POLICY_VERSION,
    NEW_TRUST_POLICY_VERSION,
    TRUST_POLICY_VERSION,
    get_trust_policy,
)
from .engine import POLICY_VERSION, TREATMENT_VERSION
from .human_review import HumanReviewRecord, is_human_review_current
from .instruction_gate import (
    CLASSIFIER_VERSION as INSTRUCTION_CLASSIFIER_VERSION,
    GATE_VERSION as INSTRUCTION_GATE_VERSION,
    classify_instruction,
    gate_instruction,
)
from .model import KnowledgeUnit, Range, unit_to_dict
from .signed_calibration import (
    SIGNED_CALIBRATION_SCHEMA,
    SignedCalibration,
    signed_calibration_from_json,
)
from .source_gate import (
    CLASSIFIER_VERSION as SOURCE_CLASSIFIER_VERSION,
    GATE_VERSION as SOURCE_GATE_VERSION,
    classify_source,
    gate_knowledge_unit,
)


class BodyConstructionEligibility(str, Enum):
    ELIGIBLE = "eligible"
    BLOCKED_BY_HUMAN_REJECTION = "blocked_by_human_rejection"
    BLOCKED_NEEDS_SPLIT = "blocked_needs_split"
    BLOCKED_UNCERTAIN = "blocked_uncertain"
    AWAITING_HUMAN_CALIBRATION = "awaiting_human_calibration"
    STALE_HUMAN_CALIBRATION = "stale_human_calibration"
    BLOCKED_MACHINE_GATE = "blocked_machine_gate"
    BLOCKED_CONFLICT_DUPLICATE = "blocked_conflict_duplicate"


@dataclass(frozen=True)
class CalibrationArtifactBundle:
    """Raw artifacts supplied by a caller for validation.

    ``packet`` values may be decoded mappings or their original JSON text.
    No trust root is accepted from this object; roots are selected solely from
    :mod:`calibration_trust`.
    """

    c31_packet: Any | None = None
    c31_artifact: Any | None = None
    c42_packet: Any | None = None
    c42_artifact: Any | None = None


TrustedHumanCalibrationBundle = CalibrationArtifactBundle


@dataclass(frozen=True)
class TrustedHumanCalibration:
    unit_id: str
    unit_revision: str
    unit_state_digest: str
    source_hash: str
    source_ranges: tuple[Mapping[str, Any], ...]
    relative_path: str
    original_human_label: str
    normalized_decision: str
    normalization_reason: str
    human_signed: bool
    current: bool
    source_schema: str
    trust_policy_version: str
    trust_root: str
    artifact_revision: str
    packet_id: str
    packet_revision: str
    binding_revision: str
    source_identity: str
    source_class: str
    source_class_proof: str
    source_classification_revision: str
    source_gate_revision: str
    instruction_classification_revision: str
    instruction_gate_revision: str
    policy_version: str
    treatment_version: str
    observed_treatment: str
    machine_effective_eligibility: str
    reasons: tuple[str, ...] = ()

    @property
    def human_label(self) -> str:
        return self.original_human_label

    @property
    def binding_identity(self) -> str:
        return self.binding_revision

    @property
    def knowledge_unit_state_digest(self) -> str:
        return self.unit_state_digest


@dataclass(frozen=True)
class BodyConstructionEligibilityAssessment:
    unit_id: str
    machine_effective_eligibility: str
    eligibility: BodyConstructionEligibility
    human_calibrations: tuple[TrustedHumanCalibration, ...]
    reasons: tuple[str, ...]

    @property
    def body_construction_eligibility(self) -> str:
        return self.eligibility.value

    @property
    def status(self) -> str:
        return self.eligibility.value

    @property
    def human_decisions(self) -> tuple[TrustedHumanCalibration, ...]:
        return self.human_calibrations

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit_id": self.unit_id,
            "machine_effective_eligibility": self.machine_effective_eligibility,
            "body_construction_eligibility": self.eligibility.value,
            "human_calibrations": [
                {**vars(item), "source_ranges": [dict(v) for v in item.source_ranges],
                 "normalized_decision": item.normalized_decision}
                for item in self.human_calibrations
            ],
            "reasons": list(self.reasons),
        }


_C31_ITEM_FIELDS = frozenset(SignedCalibration.__dataclass_fields__)  # only for documentation/type stability
_C42_TOP_FIELDS = frozenset({
    "schema_version", "packet_id", "packet_file_sha256", "packet_revision", "pool_revision",
    "selection_revision", "reviewer_role", "review_kind", "human_signed", "agent_authored",
    "review_timestamp", "timestamp_kind", "provenance", "owner_event_id", "owner_event_revision",
    "item_count", "items", "artifact_revision",
})
_C42_ITEM_FIELDS = frozenset({
    "index", "unit_id", "item_revision", "unit_revision", "source_identity", "relative_path",
    "source_hash", "source_ranges", "source_class", "source_class_proof",
    "source_classification_revision", "source_gate", "source_gate_revision",
    "instruction_classification_revision", "instruction_semantics", "instruction_gate",
    "instruction_gate_revision", "effective_eligibility", "observed_treatment", "versions",
    "agent_recommendation", "human_label", "human_reasons", "human_signed", "review_timestamp",
    "binding_revision",
})
_C42_PACKET_TOP_FIELDS = frozenset({
    "human_signed", "item_count", "items", "packet_id", "pool_revision",
    "review_status", "schema_version", "selection_revision",
})
_C42_PACKET_ITEM_FIELDS = frozenset({
    "agent_reason", "agent_recommendation", "human_decision", "human_signed",
    "item_revision", "machine_assessment", "review_cautions", "review_question",
    "selection_role", "selection_title", "source", "unit_id",
})
_LABELS = frozenset({"approve_knowledge", "reject_protocol", "needs_split", "uncertain", "correct", "false_preserve", "false_advisory", "false_defer", "false_unknown"})


class _NoBinding(LookupError):
    """The valid artifact is unrelated to the Unit being assessed."""


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _mapping(value: Any, name: str) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, (str, bytes)):
        try:
            parsed = json.loads(value)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"{name} is not valid JSON") from exc
        if isinstance(parsed, Mapping):
            return parsed
    raise ValueError(f"{name} must be an object or JSON")


def _raw_json(value: Any, name: str) -> tuple[Mapping[str, Any], bytes]:
    if isinstance(value, bytes):
        raw = value
        parsed = _mapping(raw, name)
    elif isinstance(value, str):
        raw = value.encode("utf-8")
        parsed = _mapping(value, name)
    elif isinstance(value, Mapping):
        parsed = value
        raw = (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")
    else:
        raise ValueError(f"{name} must be JSON")
    return parsed, raw


def _raw_for(unit: KnowledgeUnit, source: bytes | str | Mapping[str, bytes]) -> bytes:
    if isinstance(source, str):
        raw = source.encode("utf-8")
    elif isinstance(source, bytes):
        raw = source
    elif isinstance(source, Mapping) and isinstance(source.get(unit.unit_id), bytes):
        raw = source[unit.unit_id]
    elif isinstance(source, Mapping) and isinstance(source.get(unit.primary_source_path), bytes):
        raw = source[unit.primary_source_path]
    else:
        raise ValueError("source does not contain current unit bytes")
    return raw


def _ranges(value: Any) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("source_ranges are required")
    result = []
    for row in value:
        if not isinstance(row, Mapping) or set(row) != {"relative_path", "start_line", "end_line", "anchor"}:
            raise ValueError("invalid source range")
        Range(row["relative_path"], row["start_line"], row["end_line"], row["anchor"])
        result.append(dict(row))
    return tuple(result)


def _range_dicts(unit: KnowledgeUnit) -> tuple[Mapping[str, Any], ...]:
    return tuple({"relative_path": r.relative_path, "start_line": r.start_line, "end_line": r.end_line, "anchor": r.anchor} for r in unit.source_ranges)


def _machine(unit: KnowledgeUnit, raw: bytes):
    source_classification = classify_source(unit)
    source_gate = gate_knowledge_unit(unit, classification=source_classification)
    instruction_classification = classify_instruction(unit, raw)
    instruction_gate = gate_instruction(unit, source=raw, classification=instruction_classification, source_gate=source_gate)
    return source_classification, source_gate, instruction_classification, instruction_gate


def _normalize(label: str, treatment: str) -> tuple[str, str]:
    if label == "approve_knowledge":
        return "approve_knowledge", "owner explicitly approved the knowledge candidate"
    if label == "reject_protocol":
        return "reject_protocol", "owner rejected this unit for preserved-body construction"
    if label == "needs_split":
        return "needs_split", "owner requires a split before any whole-unit construction"
    if label == "uncertain":
        return "uncertain", "owner marked the evidence uncertain"
    if label == "correct" and treatment == "preserve_candidate":
        return "approve_knowledge", "legacy correct label is projected only for a preserve candidate"
    if label == "false_preserve":
        return "reject_protocol", "legacy false-preserve label vetoes preserved-body construction"
    if label in {"false_unknown", "false_advisory", "false_defer"}:
        return "uncertain", f"legacy {label} is conservatively projected to uncertain"
    return "uncertain", "legacy label/treatment pair is not safe to project"


def _record(unit: KnowledgeUnit, raw: bytes, *, item: Mapping[str, Any], artifact_revision: str, packet_id: str, packet_revision: str, schema: str, trust_root: str, binding_revision: str, source_identity: str, source_class: str, source_proof: str, source_class_revision: str, source_gate_revision: str, instruction_class_revision: str, instruction_gate_revision: str, label: str, reasons: Sequence[str], human_signed: bool, observed_treatment: str, effective: str, versions: Mapping[str, Any]) -> TrustedHumanCalibration:
    sc, sg, ic, ig = _machine(unit, raw)
    actual_hash = hashlib.sha256(raw).hexdigest()
    expected_ranges = _range_dicts(unit)
    def fail(message: str) -> None:
        raise ValueError(message)
    if not human_signed:
        fail("human calibration is unsigned")
    if unit.evidence_revision != item.get("unit_revision") or actual_hash != item.get("source_hash"):
        fail("human calibration is stale against current unit/source")
    if expected_ranges != _ranges(item.get("source_ranges")):
        fail("human source ranges are stale")
    if observed_treatment != unit.treatment or effective != ig.effective_eligibility:
        fail("human calibration machine binding is stale")
    if source_identity and source_identity != unit.source_identity:
        fail("source identity is stale")
    if (source_class, source_proof, source_class_revision, source_gate_revision) != (sc.source_class, sc.class_proof, sc.evidence_revision, sg.gate_revision):
        fail("source gate binding is stale")
    if (instruction_class_revision, instruction_gate_revision) != (ic.classification_revision, ig.gate_revision):
        fail("instruction gate binding is stale")
    if item.get("instruction_semantics") != ic.instruction_semantics:
        fail("instruction semantics binding is stale")
    if not isinstance(versions, Mapping):
        fail("policy or treatment version binding is stale")
    if "c2_policy" in versions:
        if versions.get("c2_policy") != [unit.policy_version] or versions.get("c2_treatment") != [unit.treatment_version]:
            fail("policy or treatment version binding is stale")
    else:
        old_policy = get_trust_policy(TRUST_POLICY_VERSION)
        expected_versions = {
            "policy_version": unit.policy_version, "treatment_version": unit.treatment_version,
            "source_classifier_version": sc.classifier_version, "source_gate_version": sg.gate_version,
            "instruction_classifier_version": ic.classifier_version, "instruction_gate_version": ig.gate_version,
            "review_contract_version": old_policy["review_contract_version"],
        }
        if dict(versions) != expected_versions:
            fail("legacy version binding is stale")
    normalized, reason = _normalize(label, observed_treatment)
    return TrustedHumanCalibration(
        unit.unit_id, unit.evidence_revision, _digest(unit_to_dict(unit)), actual_hash, expected_ranges,
        unit.primary_source_path, label, normalized, reason,
        True, True, schema, NEW_TRUST_POLICY_VERSION, trust_root, artifact_revision, packet_id,
        packet_revision, binding_revision, unit.source_identity, sc.source_class, sc.class_proof,
        sc.evidence_revision, sg.gate_revision, ic.classification_revision, ig.gate_revision,
        unit.policy_version, unit.treatment_version, unit.treatment, ig.effective_eligibility,
        tuple(reasons),
    )


def _validate_c31(unit: KnowledgeUnit, raw: bytes, packet_value: Any, artifact_value: Any) -> TrustedHumanCalibration:
    root = _require_calibration_root(SIGNED_CALIBRATION_SCHEMA)
    if isinstance(artifact_value, SignedCalibration):
        artifact = artifact_value
    else:
        artifact_json = artifact_value if isinstance(artifact_value, str) else json.dumps(artifact_value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        artifact = signed_calibration_from_json(artifact_json)
    if artifact.artifact_revision != root["artifact_revision"] or artifact.packet_id != root["packet_id"] or artifact.schema_version != root["schema_version"] or artifact.item_count != root["item_count"]:
        raise ValueError("C3.1 artifact is not the code-owned trusted root")
    packet, packet_raw = _raw_json(packet_value, "C3.1 packet")
    if hashlib.sha256(packet_raw).hexdigest() != artifact.original_packet_sha256 or packet.get("packet_id") != root["packet_id"]:
        raise ValueError("C3.1 packet identity or raw digest mismatch")
    items = packet.get("items")
    if not isinstance(items, list) or len(items) != root["item_count"]:
        raise ValueError("C3.1 packet item count is invalid")
    for packet_item in items:
        if not isinstance(packet_item, Mapping) or packet_item.get("item_revision") != _digest({k: packet_item[k] for k in packet_item if k != "item_revision"}):
            raise ValueError("C3.1 packet item digest is invalid")
    matches = [item for item in artifact.items if item.unit_id == unit.unit_id]
    if not matches:
        raise _NoBinding("C3.1 artifact has no binding for this unit")
    if len(matches) != 1:
        raise ValueError("C3.1 artifact has duplicate bindings for this unit")
    item = matches[0]
    packet_item = next((v for v in items if v.get("unit_id") == unit.unit_id), None)
    if packet_item is None or packet_item.get("item_revision") != item.item_revision:
        raise ValueError("C3.1 packet/item binding mismatch")
    record_data = {
        "review_kind": item.review_kind, "reviewer_id": item.reviewer_id, "reviewer_role": item.reviewer_role,
        "review_timestamp": item.review_timestamp, "human_signed": item.human_signed, "review_label": item.human_label,
        "review_reasons": item.human_reasons, "unit_id": item.unit_id, "unit_revision": item.unit_revision,
        "observed_treatment": item.observed_treatment, "source_hash": item.source_hash, "source_ranges": list(item.source_ranges),
        "source_class": item.source_class, "source_class_proof": item.source_class_proof,
        "source_classifier_version": item.source_classifier_version, "source_gate_version": item.source_gate_version,
        "instruction_semantics": item.instruction_semantics, "instruction_classification_revision": item.instruction_classification_revision,
        "instruction_classifier_version": item.instruction_classifier_version, "instruction_gate_version": item.instruction_gate_version,
        "policy_version": item.policy_version, "treatment_version": item.treatment_version,
        "review_contract_version": item.review_contract_version, "record_revision": item.inner_human_record_revision,
    }
    record = HumanReviewRecord(**record_data)
    sc, sg, ic, ig = _machine(unit, raw)
    if not is_human_review_current(record, unit, raw, source_gate=sg, instruction_classification=ic, instruction_gate=ig):
        raise ValueError("C3.1 human record is stale")
    return _record(unit, raw, item=item.to_dict(), artifact_revision=artifact.artifact_revision, packet_id=artifact.packet_id, packet_revision=artifact.original_packet_revision, schema=artifact.schema_version, trust_root=root["root_id"], binding_revision=item.binding_revision, source_identity="", source_class=item.source_class, source_proof=item.source_class_proof, source_class_revision=item.source_class_proof, source_gate_revision=sg.gate_revision, instruction_class_revision=item.instruction_classification_revision, instruction_gate_revision=ig.gate_revision, label=item.human_label, reasons=item.human_reasons, human_signed=item.human_signed, observed_treatment=item.observed_treatment, effective=item.effective_eligibility, versions=item.all_versions)


def _validate_c42(unit: KnowledgeUnit, raw: bytes, packet_value: Any, artifact_value: Any) -> TrustedHumanCalibration:
    root = _require_calibration_root("c4.2-a-owner-calibration-binding-1")
    artifact, _ = _raw_json(artifact_value, "C4.2 artifact")
    if set(artifact) != _C42_TOP_FIELDS or any(artifact.get(key) != root.get(key) for key in ("artifact_revision", "packet_id", "packet_revision", "schema_version", "pool_revision", "selection_revision", "owner_event_revision", "item_count")):
        raise ValueError("C4.2 artifact is not the code-owned trusted root")
    if artifact.get("reviewer_role") != "owner" or artifact.get("review_kind") != "human_review" or artifact.get("human_signed") is not True or artifact.get("agent_authored") is not False or artifact.get("timestamp_kind") != "binding_recorded_at":
        raise ValueError("C4.2 artifact is not an owner signature")
    provenance = artifact.get("provenance")
    if not isinstance(provenance, Mapping) or provenance.get("source_kind") != "owner_explicit_message" or provenance.get("recorded_by") != "agent_recorder" or provenance.get("agent_recommendations_not_used_as_decisions") is not True:
        raise ValueError("C4.2 provenance is not owner-bound")
    packet, packet_raw = _raw_json(packet_value, "C4.2 packet")
    if set(packet) != _C42_PACKET_TOP_FIELDS or hashlib.sha256(packet_raw).hexdigest() != artifact.get("packet_file_sha256") or packet.get("packet_id") != root["packet_id"] or packet.get("schema_version") != "c4.2-a-human-calibration-packet-1" or packet.get("human_signed") is not False:
        raise ValueError("C4.2 packet identity or digest mismatch")
    if packet.get("pool_revision") != root["pool_revision"] or packet.get("selection_revision") != root["selection_revision"] or packet.get("review_status") != "pending_human_review":
        raise ValueError("C4.2 packet metadata is not the code-owned root")
    packet_items = packet.get("items")
    if not isinstance(packet_items, list) or len(packet_items) != root["item_count"]:
        raise ValueError("C4.2 packet item count is invalid")
    for packet_item in packet_items:
        if not isinstance(packet_item, Mapping) or set(packet_item) != _C42_PACKET_ITEM_FIELDS or packet_item.get("human_signed") is not False or packet_item.get("item_revision") != _digest({k: packet_item[k] for k in packet_item if k != "item_revision"}):
            raise ValueError("C4.2 packet item is changed or has an unknown schema")
    if artifact.get("artifact_revision") != _digest({k: artifact[k] for k in artifact if k != "artifact_revision"}):
        raise ValueError("C4.2 artifact digest is invalid")
    items = artifact.get("items")
    if not isinstance(items, list) or len(items) != root["item_count"]:
        raise ValueError("C4.2 item count is invalid")
    match = [item for item in items if isinstance(item, Mapping) and item.get("unit_id") == unit.unit_id]
    if not match:
        raise _NoBinding("C4.2 artifact has no binding for this unit")
    if len(match) != 1:
        raise ValueError("C4.2 artifact has duplicate bindings for this unit")
    item = match[0]
    if set(item) != _C42_ITEM_FIELDS or item.get("binding_revision") != _digest({k: item[k] for k in item if k != "binding_revision"}):
        raise ValueError("C4.2 item binding digest is invalid")
    packet_item = next((v for v in packet_items if v.get("unit_id") == unit.unit_id), None)
    if packet_item is None or packet_item.get("item_revision") != item.get("item_revision"):
        raise ValueError("C4.2 packet/item binding mismatch")
    versions = item.get("versions")
    expected_versions = {
        "c2_policy": [POLICY_VERSION],
        "c2_treatment": [TREATMENT_VERSION],
        "instruction_classifier": [INSTRUCTION_CLASSIFIER_VERSION],
        "instruction_gate": [INSTRUCTION_GATE_VERSION],
        "packet_schema": "c4.2-a-human-calibration-packet-1",
        "selection_policy": "c4.2-a-review-cohort-policy-1",
        "source_classifier": [SOURCE_CLASSIFIER_VERSION],
        "source_gate": [SOURCE_GATE_VERSION],
    }
    if not isinstance(versions, Mapping) or dict(versions) != expected_versions:
        raise ValueError("C4.2 versions are not current")
    return _record(unit, raw, item=item, artifact_revision=artifact["artifact_revision"], packet_id=artifact["packet_id"], packet_revision=artifact["packet_revision"], schema=artifact["schema_version"], trust_root=root["root_id"], binding_revision=item["binding_revision"], source_identity=item["source_identity"], source_class=item["source_class"], source_proof=item["source_class_proof"], source_class_revision=item["source_classification_revision"], source_gate_revision=item["source_gate_revision"], instruction_class_revision=item["instruction_classification_revision"], instruction_gate_revision=item["instruction_gate_revision"], label=item["human_label"], reasons=item["human_reasons"], human_signed=item["human_signed"], observed_treatment=item["observed_treatment"], effective=item["effective_eligibility"], versions=versions)


def _bundle_parts(artifacts: Any) -> list[tuple[str, Any, Any]]:
    if artifacts is None:
        return []
    if isinstance(artifacts, CalibrationArtifactBundle):
        return [
            (name, packet, artifact)
            for name, packet, artifact in (
                ("c31", artifacts.c31_packet, artifacts.c31_artifact),
                ("c42", artifacts.c42_packet, artifacts.c42_artifact),
            )
            if packet is not None or artifact is not None
        ]
    if isinstance(artifacts, Mapping):
        allowed = {"c31", "c42", "c31_packet", "c31_artifact", "c42_packet", "c42_artifact"}
        if set(artifacts) - allowed:
            raise ValueError("artifact bundle has unknown or caller-controlled fields")
        result = []
        for name in ("c31", "c42"):
            nested, packet_key, artifact_key = name in artifacts, f"{name}_packet", f"{name}_artifact"
            if nested and (packet_key in artifacts or artifact_key in artifacts):
                raise ValueError(f"ambiguous {name} artifact bundle")
            if nested:
                value = artifacts[name]
                if not isinstance(value, Mapping) or set(value) != {"packet", "artifact"}:
                    raise ValueError(f"{name} bundle must contain exactly packet and artifact")
                packet, artifact = value["packet"], value["artifact"]
            else:
                packet, artifact = artifacts.get(packet_key), artifacts.get(artifact_key)
            if packet is not None or artifact is not None:
                result.append((name, packet, artifact))
        return result
    if isinstance(artifacts, (list, tuple)):
        result = []
        for value in artifacts:
            if isinstance(value, tuple) and len(value) == 3 and value[0] in {"c31", "c42"}:
                result.append((value[0], value[1], value[2]))
                continue
            if isinstance(value, list) and len(value) == 3 and value[0] in {"c31", "c42"}:
                result.append((value[0], value[1], value[2]))
                continue
            raise ValueError("artifact sequence entries must be explicit (c31|c42, packet, artifact)")
        return result
    raise TypeError("artifacts must be a CalibrationArtifactBundle, mapping, or sequence")


def _combine(unit_id: str, machine_effective_eligibility: str, records: Sequence[TrustedHumanCalibration], reasons: Sequence[str] = ()) -> BodyConstructionEligibilityAssessment:
    all_reasons = list(dict.fromkeys(str(v) for v in reasons))
    machine_blocked = machine_effective_eligibility != "eligible_for_automatic_preserve"
    if machine_blocked:
        all_reasons.append("current machine eligibility gate blocks construction")
    if len(records) > 1:
        status = BodyConstructionEligibility.BLOCKED_CONFLICT_DUPLICATE
        all_reasons.append("multiple current trusted human decisions are present; no supersession exists")
    elif not records:
        status = (
            BodyConstructionEligibility.BLOCKED_MACHINE_GATE
            if machine_blocked
            else BodyConstructionEligibility.AWAITING_HUMAN_CALIBRATION
        )
        if not machine_blocked:
            all_reasons.append("no current trusted human calibration is available")
    else:
        decision = records[0].normalized_decision
        status = {
            "approve_knowledge": BodyConstructionEligibility.ELIGIBLE,
            "reject_protocol": BodyConstructionEligibility.BLOCKED_BY_HUMAN_REJECTION,
            "needs_split": BodyConstructionEligibility.BLOCKED_NEEDS_SPLIT,
            "uncertain": BodyConstructionEligibility.BLOCKED_UNCERTAIN,
        }[decision]
        all_reasons.extend(records[0].reasons)
        all_reasons.append(records[0].normalization_reason)
        if decision == "approve_knowledge" and machine_blocked:
            status = BodyConstructionEligibility.BLOCKED_MACHINE_GATE
    return BodyConstructionEligibilityAssessment(unit_id, machine_effective_eligibility, status, tuple(records), tuple(dict.fromkeys(all_reasons)))


def assess_body_construction_eligibility(unit: KnowledgeUnit, source: bytes | str | Mapping[str, bytes], artifacts: Any, *, trust_policy_version: str = NEW_TRUST_POLICY_VERSION) -> BodyConstructionEligibilityAssessment:
    """Revalidate live machine bindings and combine trusted human decisions.

    This entry point always recomputes Source Gate and Instruction Gate.  A
    caller may provide raw evidence, but cannot provide a root or a pre-made
    ``current=True`` record to bypass those checks.
    """
    if trust_policy_version != NEW_TRUST_POLICY_VERSION:
        if trust_policy_version == CURRENT_TRUST_POLICY_VERSION:
            raise ValueError("human eligibility overlay requires the new trust policy")
        get_trust_policy(trust_policy_version)
        raise ValueError("trust policy is not valid for the human eligibility overlay")
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    raw = _raw_for(unit, source)
    try:
        _, machine_gate, _, instruction_gate = _machine(unit, raw)
    except (TypeError, ValueError, KeyError) as exc:
        return BodyConstructionEligibilityAssessment(
            unit.unit_id, "unknown", BodyConstructionEligibility.STALE_HUMAN_CALIBRATION,
            (), (f"live machine binding could not be recomputed: {exc}",),
        )
    machine_effective = instruction_gate.effective_eligibility
    records: list[TrustedHumanCalibration] = []
    errors: list[str] = []
    invalid_human = False
    for name, packet, artifact in _bundle_parts(artifacts):
        if packet is None:
            errors.append(f"{name} human calibration packet is missing")
            invalid_human = True
            continue
        try:
            record = _validate_c31(unit, raw, packet, artifact) if name == "c31" else _validate_c42(unit, raw, packet, artifact)
            records.append(record)
        except _NoBinding:
            continue
        except (TypeError, ValueError, KeyError) as exc:
            invalid_human = True
            errors.append(f"{name} human calibration invalid or stale: {exc}")
    unique = {(r.trust_root, r.binding_revision) for r in records}
    if len(unique) != len(records):
        errors.append("duplicate current trusted human calibration")
    if invalid_human:
        errors.append("a supplied human calibration failed closed validation")
    result = _combine(unit.unit_id, machine_effective, records, errors)
    if invalid_human and result.status not in {
        BodyConstructionEligibility.BLOCKED_CONFLICT_DUPLICATE,
        BodyConstructionEligibility.BLOCKED_BY_HUMAN_REJECTION,
    }:
        result = BodyConstructionEligibilityAssessment(result.unit_id, result.machine_effective_eligibility, BodyConstructionEligibility.STALE_HUMAN_CALIBRATION, result.human_calibrations, result.reasons)
    return result


__all__ = [
    "BodyConstructionEligibility", "CalibrationArtifactBundle", "TrustedHumanCalibrationBundle",
    "TrustedHumanCalibration", "BodyConstructionEligibilityAssessment",
    "assess_body_construction_eligibility",
]
