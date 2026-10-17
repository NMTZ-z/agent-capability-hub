"""Immutable, explicit plans and results for generic preserved bodies.

This module intentionally contains no source selection policy.  A caller must
provide every source range and every governance binding in a plan.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ach.surfaces.model import _canonical_bytes

from .model import ExcludedRange, KnowledgeUnit, Range, _freeze, _thaw, unit_to_dict
from .body_model import BodyFidelity
from .signed_calibration import SignedCalibration
from .calibration_trust import TRUST_POLICY_VERSION

_HEX64 = re.compile(r"^[0-9a-f]{64}$")
BODY_PLAN_VERSION = "c4-generic-body-plan-1"
BODY_REVIEW_STATUS = "pending_human_review"
CONTROLLED_REASON_REGISTRY_VERSION = "c4-generic-exclusion-reasons-1"
CONTROLLED_REASON_REGISTRY = _freeze({
    "structural_whitespace": "structural whitespace does not carry knowledge",
    "structural_section_separator": "structural section separator does not carry knowledge",
    "internal_training_reference": "internal training reference is excluded from preserved knowledge",
})
CONSTRUCTION_STATUSES = frozenset({"constructed", "requires_plan_revision", "blocked", "unknown"})


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _range_dict(value: Range | ExcludedRange | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    data = {
        "relative_path": value.relative_path,
        "start_line": value.start_line,
        "end_line": value.end_line,
        "anchor": value.anchor,
    }
    if isinstance(value, ExcludedRange):
        data["reason"] = value.reason
    return data


def _ranges(values: Sequence[Range | ExcludedRange | Mapping[str, Any]], *, excluded: bool = False) -> tuple[Range | ExcludedRange, ...]:
    result: list[Range | ExcludedRange] = []
    expected = {"relative_path", "start_line", "end_line", "anchor"}
    if excluded:
        expected.add("reason")
    for item in values:
        if not isinstance(item, Mapping) or set(item) != expected:
            raise ValueError("range has missing or unknown fields")
        try:
            result.append(ExcludedRange(**item) if excluded else Range(**item))
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid range") from exc
    return tuple(result)


def _hashes(value: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(value, Mapping) or not value or any(not isinstance(k, str) or not isinstance(v, str) or not _HEX64.fullmatch(v) for k, v in value.items()):
        raise ValueError("source_hashes must map paths to SHA-256 values")
    return dict(value)


def _nonempty(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be non-empty")
    return value


def _unit_digest(unit: KnowledgeUnit) -> str:
    return _hash(unit_to_dict(unit))


@dataclass(frozen=True)
class GovernanceEvidence:
    """The current, independently derived governance bindings for a Unit."""

    source_class: str
    source_class_proof: str
    source_gate: str
    source_gate_revision: str
    instruction_semantics: str
    instruction_classification_revision: str
    instruction_gate: str
    instruction_gate_revision: str
    calibration_artifact_revision: str
    calibration_binding_revision: str
    trust_policy_version: str = ""
    calibration_packet_id: str = ""
    calibration_packet_revision: str = ""
    provenance: Mapping[str, Any] = field(default_factory=dict)
    evidence_seal: str = ""

    def __post_init__(self) -> None:
        for name in (
            "source_class", "source_gate", "source_class_proof", "source_gate_revision",
            "instruction_semantics", "instruction_classification_revision",
            "instruction_gate", "instruction_gate_revision", "calibration_artifact_revision",
            "calibration_binding_revision", "trust_policy_version", "calibration_packet_id",
            "calibration_packet_revision",
        ):
            _nonempty(getattr(self, name), name)
        if not isinstance(self.provenance, Mapping) or not self.provenance:
            raise ValueError("provenance must be a mapping")
        object.__setattr__(self, "provenance", _freeze(self.provenance))
        if not _HEX64.fullmatch(self.evidence_seal or ""):
            raise ValueError("evidence_seal must be a SHA-256")
        if self.evidence_seal != _hash(self.to_dict(include_seal=False)):
            raise ValueError("governance evidence seal does not match fields")

    def to_dict(self, *, include_seal: bool = True) -> dict[str, Any]:
        data = {
            "source_class": self.source_class,
            "source_class_proof": self.source_class_proof,
            "source_gate": self.source_gate,
            "source_gate_revision": self.source_gate_revision,
            "instruction_semantics": self.instruction_semantics,
            "instruction_classification_revision": self.instruction_classification_revision,
            "instruction_gate": self.instruction_gate,
            "instruction_gate_revision": self.instruction_gate_revision,
            "calibration_artifact_revision": self.calibration_artifact_revision,
            "calibration_binding_revision": self.calibration_binding_revision,
            "trust_policy_version": self.trust_policy_version,
            "calibration_packet_id": self.calibration_packet_id,
            "calibration_packet_revision": self.calibration_packet_revision,
            "provenance": _thaw(self.provenance),
        }
        if include_seal:
            data["evidence_seal"] = self.evidence_seal
        return data


_GOVERNANCE_FIELDS = frozenset({
    "source_class", "source_class_proof", "source_gate", "source_gate_revision",
    "instruction_semantics", "instruction_classification_revision", "instruction_gate",
    "instruction_gate_revision", "calibration_artifact_revision", "calibration_binding_revision",
    "trust_policy_version", "calibration_packet_id", "calibration_packet_revision",
    "provenance", "evidence_seal",
})


def governance_evidence_from_dict(data: Mapping[str, Any]) -> GovernanceEvidence:
    if not isinstance(data, Mapping) or set(data) != _GOVERNANCE_FIELDS:
        raise ValueError("governance evidence has missing or unknown fields")
    return GovernanceEvidence(**dict(data))


def governance_evidence_to_json(value: GovernanceEvidence) -> str:
    if not isinstance(value, GovernanceEvidence):
        raise TypeError("value must be GovernanceEvidence")
    return json.dumps(value.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def governance_evidence_from_json(data: str) -> GovernanceEvidence:
    try:
        return governance_evidence_from_dict(json.loads(data))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid governance evidence JSON") from exc


@dataclass(frozen=True)
class BodyConstructionPlan:
    unit_id: str
    unit_revision: str
    unit_state_digest: str
    source_identity: str
    source_hashes: Mapping[str, str]
    source_ranges: tuple[Range, ...]
    retained_ranges: tuple[Range, ...]
    excluded_ranges: tuple[ExcludedRange, ...]
    controlled_reason_registry: Mapping[str, str]
    controlled_reason_registry_version: str
    source_class: str
    source_class_proof: str
    source_gate_revision: str
    instruction_classification_revision: str
    instruction_gate_revision: str
    calibration_artifact_revision: str
    calibration_binding_revision: str
    author: str
    review: Mapping[str, Any]
    provenance: Mapping[str, Any]
    plan_id: str = ""
    plan_revision: str = ""
    plan_version: str = BODY_PLAN_VERSION

    @property
    def knowledge_unit_id(self) -> str:
        return self.unit_id

    @property
    def knowledge_unit_revision(self) -> str:
        return self.unit_revision

    @property
    def knowledge_unit_state_digest(self) -> str:
        return self.unit_state_digest

    def __post_init__(self) -> None:
        _nonempty(self.unit_id, "unit_id")
        for name in ("unit_revision", "unit_state_digest"):
            if not _HEX64.fullmatch(getattr(self, name) or ""):
                raise ValueError(f"{name} must be a SHA-256")
        _nonempty(self.source_identity, "source_identity")
        if not isinstance(self.source_hashes, Mapping):
            raise ValueError("source_hashes must be a mapping")
        object.__setattr__(self, "source_hashes", _freeze(_hashes(self.source_hashes)))
        object.__setattr__(self, "source_ranges", tuple(self.source_ranges))
        object.__setattr__(self, "retained_ranges", tuple(self.retained_ranges))
        object.__setattr__(self, "excluded_ranges", tuple(self.excluded_ranges))
        if any(not isinstance(v, Range) or isinstance(v, ExcludedRange) for v in self.source_ranges + self.retained_ranges):
            raise ValueError("source and retained ranges must be Range values")
        if any(not isinstance(v, ExcludedRange) for v in self.excluded_ranges):
            raise ValueError("excluded_ranges must contain ExcludedRange values")
        if any(value.reason not in CONTROLLED_REASON_REGISTRY for value in self.excluded_ranges):
            raise ValueError("excluded range reason is not in the fixed production registry")
        if not isinstance(self.controlled_reason_registry, Mapping) or dict(self.controlled_reason_registry) != CONTROLLED_REASON_REGISTRY:
            raise ValueError("controlled_reason_registry must equal the fixed production registry")
        object.__setattr__(self, "controlled_reason_registry", _freeze(self.controlled_reason_registry))
        if self.controlled_reason_registry_version != CONTROLLED_REASON_REGISTRY_VERSION:
            raise ValueError("controlled_reason_registry_version is not the production registry")
        for name in ("source_class", "source_class_proof", "source_gate_revision", "instruction_classification_revision", "instruction_gate_revision", "calibration_artifact_revision", "calibration_binding_revision", "plan_version"):
            _nonempty(getattr(self, name), name)
        if not isinstance(self.author, (str, Mapping)) or (isinstance(self.author, str) and not self.author.strip()) or (isinstance(self.author, Mapping) and not self.author):
            raise ValueError("author must be a non-empty identity")
        object.__setattr__(self, "author", _freeze(self.author) if isinstance(self.author, Mapping) else self.author)
        if not isinstance(self.review, Mapping) or not isinstance(self.provenance, Mapping):
            raise ValueError("review and provenance must be mappings")
        object.__setattr__(self, "review", _freeze(self.review))
        object.__setattr__(self, "provenance", _freeze(self.provenance))
        if self.plan_id and not _HEX64.fullmatch(self.plan_id):
            raise ValueError("plan_id must be a SHA-256")
        if self.plan_revision and not _HEX64.fullmatch(self.plan_revision):
            raise ValueError("plan_revision must be a SHA-256")
        expected_id = _hash(self._identity_payload())
        expected_revision = _hash(self._revision_payload(plan_id=self.plan_id or expected_id))
        if self.plan_id and self.plan_id != expected_id:
            raise ValueError("plan_id does not match fields")
        if self.plan_revision and self.plan_revision != expected_revision:
            raise ValueError("plan_revision does not match fields")
        object.__setattr__(self, "plan_id", expected_id)
        object.__setattr__(self, "plan_revision", expected_revision)

    def _identity_payload(self) -> dict[str, Any]:
        return {
            "unit_id": self.unit_id, "unit_revision": self.unit_revision, "unit_state_digest": self.unit_state_digest,
            "source_identity": self.source_identity, "source_hashes": _thaw(self.source_hashes),
            "source_ranges": [_range_dict(v) for v in self.source_ranges],
            "retained_ranges": [_range_dict(v) for v in self.retained_ranges],
            "excluded_ranges": [_range_dict(v) for v in self.excluded_ranges],
            "controlled_reason_registry": _thaw(self.controlled_reason_registry),
            "controlled_reason_registry_version": self.controlled_reason_registry_version,
            "source_class": self.source_class, "source_class_proof": self.source_class_proof,
            "source_gate_revision": self.source_gate_revision,
            "instruction_classification_revision": self.instruction_classification_revision,
            "instruction_gate_revision": self.instruction_gate_revision,
            "calibration_artifact_revision": self.calibration_artifact_revision,
            "calibration_binding_revision": self.calibration_binding_revision,
            "author": _thaw(self.author) if isinstance(self.author, Mapping) else self.author,
            "review": _thaw(self.review), "provenance": _thaw(self.provenance),
            "plan_version": self.plan_version,
        }

    def _revision_payload(self, *, plan_id: str | None = None) -> dict[str, Any]:
        return {"plan_id": plan_id or self.plan_id, **self._identity_payload()}

    def to_dict(self, *, include_revision: bool = True) -> dict[str, Any]:
        data = self._identity_payload()
        data.update({"plan_id": self.plan_id, "plan_revision": self.plan_revision} if include_revision else {"plan_id": self.plan_id})
        return data


_PLAN_FIELDS = frozenset({
    "unit_id", "unit_revision", "unit_state_digest", "source_identity", "source_hashes",
    "source_ranges", "retained_ranges", "excluded_ranges", "controlled_reason_registry",
    "controlled_reason_registry_version", "source_class", "source_class_proof", "source_gate_revision",
    "instruction_classification_revision", "instruction_gate_revision", "calibration_artifact_revision",
    "calibration_binding_revision", "author", "review", "provenance", "plan_id", "plan_revision", "plan_version",
})


def body_construction_plan_from_dict(data: Mapping[str, Any]) -> BodyConstructionPlan:
    if not isinstance(data, Mapping) or set(data) != _PLAN_FIELDS:
        raise ValueError("body construction plan has missing or unknown fields")
    return BodyConstructionPlan(
        unit_id=data["unit_id"], unit_revision=data["unit_revision"], unit_state_digest=data["unit_state_digest"],
        source_identity=data["source_identity"], source_hashes=_hashes(data["source_hashes"]),
        source_ranges=_ranges(data["source_ranges"]), retained_ranges=_ranges(data["retained_ranges"]),
        excluded_ranges=_ranges(data["excluded_ranges"], excluded=True), controlled_reason_registry=data["controlled_reason_registry"],
        controlled_reason_registry_version=data["controlled_reason_registry_version"], source_class=data["source_class"],
        source_class_proof=data["source_class_proof"], source_gate_revision=data["source_gate_revision"],
        instruction_classification_revision=data["instruction_classification_revision"], instruction_gate_revision=data["instruction_gate_revision"],
        calibration_artifact_revision=data["calibration_artifact_revision"], calibration_binding_revision=data["calibration_binding_revision"],
        author=data["author"], review=data["review"], provenance=data["provenance"], plan_id=data["plan_id"],
        plan_revision=data["plan_revision"], plan_version=data["plan_version"],
    )


def body_construction_plan_to_json(plan: BodyConstructionPlan) -> str:
    if not isinstance(plan, BodyConstructionPlan):
        raise TypeError("plan must be a BodyConstructionPlan")
    return json.dumps(plan.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def body_construction_plan_from_json(data: str) -> BodyConstructionPlan:
    try:
        parsed = json.loads(data)
        return body_construction_plan_from_dict(parsed)
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid body construction plan JSON") from exc


@dataclass(frozen=True)
class GenericPreservedBodyCandidate:
    candidate_id: str
    plan_id: str
    plan_revision: str
    unit_id: str
    unit_revision: str
    unit_state_digest: str
    source_identity: str
    source_hashes: Mapping[str, str]
    source_ranges: tuple[Range, ...]
    retained_ranges: tuple[Range, ...]
    excluded_ranges: tuple[ExcludedRange, ...]
    body_text: str
    body_sha256: str
    governance: GovernanceEvidence
    context_independent: bool
    context_findings: tuple[str, ...]
    construction_status: str
    construction_mode: str = "exact_preserve"
    fidelity: BodyFidelity | None = None
    provenance: Mapping[str, Any] = field(default_factory=dict)
    candidate_revision: str = ""
    body_human_signed: bool = False
    review_status: str = BODY_REVIEW_STATUS
    signature_transferable: bool = False

    @property
    def knowledge_unit_id(self) -> str:
        return self.unit_id

    @property
    def knowledge_unit_revision(self) -> str:
        return self.unit_revision

    @property
    def knowledge_unit_state_digest(self) -> str:
        return self.unit_state_digest

    @property
    def retained_source_lines(self) -> int:
        return self.fidelity.retained_source_lines if self.fidelity else sum(v.end_line - v.start_line + 1 for v in self.retained_ranges)

    @property
    def candidate_source_lines(self) -> int:
        return self.fidelity.candidate_source_lines if self.fidelity else len(self.body_text.splitlines())

    @property
    def fidelity_ratio(self) -> float:
        return self.fidelity.fidelity_ratio if self.fidelity else 1.0

    @property
    def review_packet(self) -> "GenericBodyReviewPacket":
        from .body_construction import derive_generic_body_review_packet
        return derive_generic_body_review_packet(self)

    def __post_init__(self) -> None:
        for name in ("candidate_id", "plan_id", "plan_revision", "unit_revision", "unit_state_digest", "body_sha256"):
            if not _HEX64.fullmatch(getattr(self, name) or ""):
                raise ValueError(f"{name} must be a SHA-256")
        _nonempty(self.unit_id, "unit_id"); _nonempty(self.source_identity, "source_identity")
        if not isinstance(self.body_text, str) or not self.body_text:
            raise ValueError("body_text must be non-empty")
        if self.construction_mode != "exact_preserve":
            raise ValueError("generic body construction mode must be exact_preserve")
        if self.construction_status not in CONSTRUCTION_STATUSES:
            raise ValueError("invalid generic construction status")
        if hashlib.sha256(self.body_text.encode("utf-8")).hexdigest() != self.body_sha256:
            raise ValueError("body_sha256 does not match body_text")
        expected_id = _hash({"plan_id": self.plan_id, "plan_revision": self.plan_revision, "body_sha256": self.body_sha256})
        if self.candidate_id != expected_id:
            raise ValueError("candidate_id does not match plan and body")
        if not isinstance(self.governance, GovernanceEvidence):
            raise ValueError("governance must be GovernanceEvidence")
        if self.fidelity is not None and not isinstance(self.fidelity, BodyFidelity):
            raise ValueError("fidelity must be BodyFidelity")
        if not isinstance(self.provenance, Mapping):
            raise ValueError("provenance must be a mapping")
        object.__setattr__(self, "provenance", _freeze(self.provenance))
        if not isinstance(self.context_independent, bool) or any(not isinstance(v, str) for v in self.context_findings):
            raise ValueError("invalid context findings")
        if self.body_human_signed is not False or self.review_status != BODY_REVIEW_STATUS or self.signature_transferable is not False:
            raise ValueError("generic body signatures are pending and non-transferable")
        if self.candidate_revision and not _HEX64.fullmatch(self.candidate_revision):
            raise ValueError("candidate_revision must be a SHA-256")
        object.__setattr__(self, "source_hashes", _freeze(_hashes(self.source_hashes)))
        object.__setattr__(self, "source_ranges", tuple(self.source_ranges)); object.__setattr__(self, "retained_ranges", tuple(self.retained_ranges)); object.__setattr__(self, "excluded_ranges", tuple(self.excluded_ranges)); object.__setattr__(self, "context_findings", tuple(self.context_findings))
        expected = _hash(self.to_dict(include_revision=False))
        if self.candidate_revision and self.candidate_revision != expected:
            raise ValueError("candidate_revision does not match fields")
        object.__setattr__(self, "candidate_revision", expected)

    def to_dict(self, *, include_revision: bool = True) -> dict[str, Any]:
        data = {
            "candidate_id": self.candidate_id, "plan_id": self.plan_id, "plan_revision": self.plan_revision,
            "unit_id": self.unit_id, "unit_revision": self.unit_revision, "unit_state_digest": self.unit_state_digest,
            "source_identity": self.source_identity, "source_hashes": _thaw(self.source_hashes),
            "source_ranges": [_range_dict(v) for v in self.source_ranges], "retained_ranges": [_range_dict(v) for v in self.retained_ranges], "excluded_ranges": [_range_dict(v) for v in self.excluded_ranges],
            "body_text": self.body_text, "body_sha256": self.body_sha256, "governance": self.governance.to_dict(),
            "context_independent": self.context_independent, "context_findings": list(self.context_findings), "construction_status": self.construction_status,
            "construction_mode": self.construction_mode,
            "fidelity": self.fidelity.to_dict() if self.fidelity is not None else None, "provenance": _thaw(self.provenance),
            "body_human_signed": self.body_human_signed, "review_status": self.review_status, "signature_transferable": self.signature_transferable,
        }
        if include_revision: data["candidate_revision"] = self.candidate_revision
        return data


_CANDIDATE_FIELDS = frozenset({"candidate_id", "plan_id", "plan_revision", "unit_id", "unit_revision", "unit_state_digest", "source_identity", "source_hashes", "source_ranges", "retained_ranges", "excluded_ranges", "body_text", "body_sha256", "governance", "context_independent", "context_findings", "construction_status", "construction_mode", "fidelity", "provenance", "candidate_revision", "body_human_signed", "review_status", "signature_transferable"})


def generic_candidate_syntax_from_dict(data: Mapping[str, Any]) -> Mapping[str, Any]:
    if not isinstance(data, Mapping) or set(data) != _CANDIDATE_FIELDS:
        raise ValueError("generic candidate has missing or unknown fields")
    return dict(data)


def generic_candidate_from_dict(data: Mapping[str, Any], *, candidate: GenericPreservedBodyCandidate | None = None, unit: KnowledgeUnit | None = None, source: bytes | Mapping[str, bytes] | None = None, governance: GovernanceEvidence | None = None, plan: BodyConstructionPlan | None = None, signed_calibration: SignedCalibration | None = None, trust_policy_version: str = TRUST_POLICY_VERSION) -> GenericPreservedBodyCandidate:
    data = generic_candidate_syntax_from_dict(data)
    if any(value is None for value in (candidate, unit, source, governance, plan, signed_calibration)):
        raise ValueError("validated candidate parsing requires candidate, Unit, source, governance, and plan")
    if not isinstance(candidate, GenericPreservedBodyCandidate):
        raise TypeError("candidate must be a GenericPreservedBodyCandidate")
    fidelity_data = data["fidelity"]
    fidelity = BodyFidelity(**fidelity_data) if isinstance(fidelity_data, Mapping) else None
    parsed = GenericPreservedBodyCandidate(
        candidate_id=data["candidate_id"], plan_id=data["plan_id"], plan_revision=data["plan_revision"], unit_id=data["unit_id"], unit_revision=data["unit_revision"], unit_state_digest=data["unit_state_digest"], source_identity=data["source_identity"], source_hashes=data["source_hashes"], source_ranges=_ranges(data["source_ranges"]), retained_ranges=_ranges(data["retained_ranges"]), excluded_ranges=_ranges(data["excluded_ranges"], excluded=True), body_text=data["body_text"], body_sha256=data["body_sha256"], governance=governance_evidence_from_dict(data["governance"]), context_independent=data["context_independent"], context_findings=tuple(data["context_findings"]), construction_status=data["construction_status"], construction_mode=data["construction_mode"], fidelity=fidelity, provenance=data["provenance"], candidate_revision=data["candidate_revision"], body_human_signed=data["body_human_signed"], review_status=data["review_status"], signature_transferable=data["signature_transferable"])
    if parsed.to_dict() != candidate.to_dict():
        raise ValueError("candidate JSON does not match the external candidate")
    from .body_construction import construct_generic_preserved_body
    if parsed.to_dict() != construct_generic_preserved_body(unit, source, governance, plan, signed_calibration, trust_policy_version=trust_policy_version).to_dict():
        raise ValueError("candidate JSON is not the external reconstruction")
    return parsed


def generic_candidate_to_json(candidate: GenericPreservedBodyCandidate) -> str:
    if not isinstance(candidate, GenericPreservedBodyCandidate): raise TypeError("candidate must be GenericPreservedBodyCandidate")
    return json.dumps(candidate.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def generic_candidate_syntax_from_json(data: str) -> Mapping[str, Any]:
    try:
        return generic_candidate_syntax_from_dict(json.loads(data))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid generic candidate JSON syntax") from exc


def generic_candidate_from_json(data: str, candidate: GenericPreservedBodyCandidate | None = None, unit: KnowledgeUnit | None = None, source: bytes | Mapping[str, bytes] | None = None, governance: GovernanceEvidence | None = None, plan: BodyConstructionPlan | None = None, signed_calibration: SignedCalibration | None = None, trust_policy_version: str = TRUST_POLICY_VERSION) -> GenericPreservedBodyCandidate:
    try: return generic_candidate_from_dict(json.loads(data), candidate=candidate, unit=unit, source=source, governance=governance, plan=plan, signed_calibration=signed_calibration, trust_policy_version=trust_policy_version)
    except (TypeError, ValueError, json.JSONDecodeError) as exc: raise ValueError("invalid generic candidate JSON") from exc


@dataclass(frozen=True)
class GenericBodyReviewPacket:
    candidate_id: str
    plan_id: str
    plan_revision: str
    candidate_body: str
    body_sha256: str
    source_ranges: tuple[Mapping[str, Any], ...]
    retained_ranges: tuple[Mapping[str, Any], ...]
    excluded_ranges: tuple[Mapping[str, Any], ...]
    governance: GovernanceEvidence
    context_independent: bool
    context_findings: tuple[str, ...]
    fidelity: BodyFidelity | None = None
    provenance: Mapping[str, Any] = field(default_factory=dict)
    review_status: str = BODY_REVIEW_STATUS
    body_human_signed: bool = False
    packet_revision: str = ""

    @property
    def signature_transferable(self) -> bool:
        return False

    def __post_init__(self) -> None:
        for name in ("candidate_id", "plan_id", "plan_revision", "body_sha256"):
            if not _HEX64.fullmatch(getattr(self, name) or ""): raise ValueError(f"{name} must be a SHA-256")
        if not isinstance(self.candidate_body, str) or not self.candidate_body: raise ValueError("candidate_body must be non-empty")
        if hashlib.sha256(self.candidate_body.encode("utf-8")).hexdigest() != self.body_sha256: raise ValueError("body hash mismatch")
        if self.candidate_id != _hash({"plan_id": self.plan_id, "plan_revision": self.plan_revision, "body_sha256": self.body_sha256}): raise ValueError("candidate_id does not match plan and body")
        if not isinstance(self.governance, GovernanceEvidence): raise ValueError("governance must be GovernanceEvidence")
        if self.fidelity is not None and not isinstance(self.fidelity, BodyFidelity): raise ValueError("fidelity must be BodyFidelity")
        if not isinstance(self.provenance, Mapping): raise ValueError("provenance must be a mapping")
        object.__setattr__(self, "provenance", _freeze(self.provenance))
        if self.review_status != BODY_REVIEW_STATUS or self.body_human_signed is not False: raise ValueError("review packet must be pending and unsigned")
        object.__setattr__(self, "source_ranges", tuple(_freeze(v) for v in self.source_ranges)); object.__setattr__(self, "retained_ranges", tuple(_freeze(v) for v in self.retained_ranges)); object.__setattr__(self, "excluded_ranges", tuple(_freeze(v) for v in self.excluded_ranges)); object.__setattr__(self, "context_findings", tuple(self.context_findings))
        expected = _hash(self.to_dict(include_revision=False))
        if self.packet_revision and self.packet_revision != expected: raise ValueError("packet_revision does not match fields")
        object.__setattr__(self, "packet_revision", expected)

    def to_dict(self, *, include_revision: bool = True) -> dict[str, Any]:
        data = {"candidate_id": self.candidate_id, "plan_id": self.plan_id, "plan_revision": self.plan_revision, "candidate_body": self.candidate_body, "body_sha256": self.body_sha256, "source_ranges": [_thaw(v) for v in self.source_ranges], "retained_ranges": [_thaw(v) for v in self.retained_ranges], "excluded_ranges": [_thaw(v) for v in self.excluded_ranges], "governance": self.governance.to_dict(), "context_independent": self.context_independent, "context_findings": list(self.context_findings), "fidelity": self.fidelity.to_dict() if self.fidelity is not None else None, "provenance": _thaw(self.provenance), "review_status": self.review_status, "body_human_signed": self.body_human_signed}
        if include_revision: data["packet_revision"] = self.packet_revision
        return data


_PACKET_FIELDS = frozenset({"candidate_id", "plan_id", "plan_revision", "candidate_body", "body_sha256", "source_ranges", "retained_ranges", "excluded_ranges", "governance", "context_independent", "context_findings", "fidelity", "provenance", "review_status", "body_human_signed", "packet_revision"})


def generic_packet_syntax_from_dict(data: Mapping[str, Any]) -> Mapping[str, Any]:
    if not isinstance(data, Mapping) or set(data) != _PACKET_FIELDS: raise ValueError("generic review packet has missing or unknown fields")
    return dict(data)


def generic_packet_from_dict(data: Mapping[str, Any], *, candidate: GenericPreservedBodyCandidate | None = None, unit: KnowledgeUnit | None = None, source: bytes | Mapping[str, bytes] | None = None, governance: GovernanceEvidence | None = None, plan: BodyConstructionPlan | None = None, signed_calibration: SignedCalibration | None = None, trust_policy_version: str = TRUST_POLICY_VERSION) -> GenericBodyReviewPacket:
    data = generic_packet_syntax_from_dict(data)
    if any(value is None for value in (candidate, unit, source, governance, plan, signed_calibration)):
        raise ValueError("validated packet parsing requires candidate, Unit, source, governance, and plan")
    if not isinstance(candidate, GenericPreservedBodyCandidate):
        raise TypeError("candidate must be a GenericPreservedBodyCandidate")
    fidelity_data = data["fidelity"]
    fidelity = BodyFidelity(**fidelity_data) if isinstance(fidelity_data, Mapping) else None
    parsed = GenericBodyReviewPacket(candidate_id=data["candidate_id"], plan_id=data["plan_id"], plan_revision=data["plan_revision"], candidate_body=data["candidate_body"], body_sha256=data["body_sha256"], source_ranges=tuple(data["source_ranges"]), retained_ranges=tuple(data["retained_ranges"]), excluded_ranges=tuple(data["excluded_ranges"]), governance=governance_evidence_from_dict(data["governance"]), context_independent=data["context_independent"], context_findings=tuple(data["context_findings"]), fidelity=fidelity, provenance=data["provenance"], review_status=data["review_status"], body_human_signed=data["body_human_signed"], packet_revision=data["packet_revision"])
    from .body_construction import construct_generic_preserved_body, derive_generic_body_review_packet
    expected = construct_generic_preserved_body(unit, source, governance, plan, signed_calibration, trust_policy_version=trust_policy_version)
    if candidate.to_dict() != expected.to_dict() or parsed != derive_generic_body_review_packet(candidate):
        raise ValueError("review packet is not derived from the external candidate and current inputs")
    return parsed


def generic_packet_to_json(packet: GenericBodyReviewPacket) -> str:
    if not isinstance(packet, GenericBodyReviewPacket): raise TypeError("packet must be GenericBodyReviewPacket")
    return json.dumps(packet.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def generic_packet_syntax_from_json(data: str) -> Mapping[str, Any]:
    try:
        return generic_packet_syntax_from_dict(json.loads(data))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid generic review packet JSON syntax") from exc


def generic_packet_from_json(data: str, candidate: GenericPreservedBodyCandidate | None = None, unit: KnowledgeUnit | None = None, source: bytes | Mapping[str, bytes] | None = None, governance: GovernanceEvidence | None = None, plan: BodyConstructionPlan | None = None, signed_calibration: SignedCalibration | None = None, trust_policy_version: str = TRUST_POLICY_VERSION) -> GenericBodyReviewPacket:
    try: return generic_packet_from_dict(json.loads(data), candidate=candidate, unit=unit, source=source, governance=governance, plan=plan, signed_calibration=signed_calibration, trust_policy_version=trust_policy_version)
    except (TypeError, ValueError, json.JSONDecodeError) as exc: raise ValueError("invalid generic review packet JSON") from exc


validated_generic_candidate_from_json = generic_candidate_from_json
validated_generic_packet_from_json = generic_packet_from_json


plan_from_json = body_construction_plan_from_json
plan_to_json = body_construction_plan_to_json
plan_from_dict = body_construction_plan_from_dict
preserved_body_candidate_from_json = generic_candidate_from_json
preserved_body_candidate_to_json = generic_candidate_to_json
preserved_body_candidate_from_dict = generic_candidate_from_dict
generic_preserved_body_candidate_from_json = generic_candidate_from_json
generic_preserved_body_candidate_to_json = generic_candidate_to_json
generic_preserved_body_candidate_from_dict = generic_candidate_from_dict
body_review_packet_from_json = generic_packet_from_json
body_review_packet_to_json = generic_packet_to_json
body_review_packet_from_dict = generic_packet_from_dict
generic_body_review_packet_from_json = generic_packet_from_json
generic_body_review_packet_to_json = generic_packet_to_json
generic_body_review_packet_from_dict = generic_packet_from_dict


__all__ = [
    "BODY_PLAN_VERSION", "BODY_REVIEW_STATUS", "CONTROLLED_REASON_REGISTRY", "CONTROLLED_REASON_REGISTRY_VERSION", "CONSTRUCTION_STATUSES", "GovernanceEvidence", "BodyConstructionPlan",
    "GenericPreservedBodyCandidate", "GenericBodyReviewPacket", "body_construction_plan_from_dict",
    "body_construction_plan_from_json", "body_construction_plan_to_json", "generic_candidate_from_dict",
    "generic_candidate_from_json", "generic_candidate_to_json", "generic_packet_from_dict",
    "generic_packet_from_json", "generic_packet_to_json", "generic_candidate_syntax_from_dict", "generic_candidate_syntax_from_json", "generic_packet_syntax_from_dict", "generic_packet_syntax_from_json", "governance_evidence_from_dict", "governance_evidence_from_json", "governance_evidence_to_json",
    "validated_generic_candidate_from_json", "validated_generic_packet_from_json",
    "plan_from_json", "plan_to_json", "preserved_body_candidate_from_json", "preserved_body_candidate_to_json",
    "plan_from_dict", "preserved_body_candidate_from_dict", "body_review_packet_from_dict", "body_review_packet_from_json", "body_review_packet_to_json",
    "generic_preserved_body_candidate_from_dict", "generic_preserved_body_candidate_from_json", "generic_preserved_body_candidate_to_json",
    "generic_body_review_packet_from_dict", "generic_body_review_packet_from_json", "generic_body_review_packet_to_json",
]
