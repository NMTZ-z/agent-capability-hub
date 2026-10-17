"""Independent owner review binding for generic preserved body packets.

This contract deliberately lives beside, rather than inside, the historical
C4 pilot compatibility module.  It records a real external owner decision and
binds it to all current body, source, Unit, plan, governance, trust, and
validator identities.  It does not infer a human decision from agent output.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping, Sequence

from ach.surfaces.model import _canonical_bytes, _freeze, _thaw

from .body_plan import BodyConstructionPlan, GenericBodyReviewPacket, GenericPreservedBodyCandidate, GovernanceEvidence
from .model import KnowledgeUnit

GENERIC_BODY_REVIEW_SCHEMA = "c4-generic-body-review-1"
GENERIC_BODY_REVIEW_CONTRACT_VERSION = "c4-generic-body-review-1"
GENERIC_BODY_REVIEW_VALIDATOR_VERSION = "c4-generic-body-validator-2"
_VALIDATOR_RULES = (
    "complete_name_boundary",
    "bare_platform_allowed",
    "protocol_context_required",
    "agent_identity",
    "host_runtime_platform_specific_instruction",
    "handoff",
)
GENERIC_BODY_REVIEW_VALIDATOR_RULES = _VALIDATOR_RULES
GENERIC_BODY_REVIEW_VALIDATOR_REVISION = hashlib.sha256(
    _canonical_bytes({"version": GENERIC_BODY_REVIEW_VALIDATOR_VERSION, "rules": _VALIDATOR_RULES})
).hexdigest()
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_OWNER_IDS = frozenset({"owner", "local_owner", "local-owner"})
_REVIEW_FIELDS = frozenset({
    "schema_version", "review_contract", "review_kind", "reviewer_role", "reviewer_id",
    "human_signed", "agent_authored", "label", "candidate_id", "candidate_revision",
    "body_sha256", "packet_revision", "unit_id", "unit_revision", "unit_state_digest",
    "source_identity", "source_hashes", "source_ranges", "retained_ranges", "excluded_ranges",
    "plan_id", "plan_revision", "governance_revision", "trust_policy_version",
    "calibration_artifact_revision", "calibration_binding_revision", "validator_version",
    "validator_revision", "review_timestamp", "timestamp_kind", "binding_revision",
})


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _range_dict(value: Any) -> dict[str, Any]:
    data = {
        "relative_path": value.relative_path,
        "start_line": value.start_line,
        "end_line": value.end_line,
        "anchor": value.anchor,
    }
    if hasattr(value, "reason"):
        data["reason"] = value.reason
    return data


def _range_values(values: Sequence[Mapping[str, Any]]) -> tuple[Mapping[str, Any], ...]:
    if not isinstance(values, (tuple, list)):
        raise ValueError("review ranges must be sequences")
    result = []
    for value in values:
        if not isinstance(value, Mapping):
            raise ValueError("review range must be a mapping")
        result.append(_freeze(dict(value)))
    return tuple(result)


def _snapshot(candidate: GenericPreservedBodyCandidate, packet: GenericBodyReviewPacket, unit: KnowledgeUnit, source: bytes | Mapping[str, bytes], plan: BodyConstructionPlan, governance: GovernanceEvidence, signed_calibration: Any) -> dict[str, Any]:
    if not isinstance(candidate, GenericPreservedBodyCandidate) or not isinstance(packet, GenericBodyReviewPacket):
        raise TypeError("candidate and packet are required")
    if not isinstance(unit, KnowledgeUnit) or not isinstance(plan, BodyConstructionPlan) or not isinstance(governance, GovernanceEvidence):
        raise TypeError("Unit, plan, and governance are required")
    if signed_calibration is None:
        raise ValueError("trusted calibration is required")
    if candidate.body_human_signed or candidate.review_status != "pending_human_review":
        raise ValueError("generic candidate must remain unsigned and pending review")
    if candidate.construction_status != "constructed" or not candidate.context_independent:
        raise ValueError("generic candidate is not an eligible body review target")
    if packet != candidate.review_packet:
        raise ValueError("packet is not derived from candidate")
    if candidate.unit_id != unit.unit_id or candidate.unit_revision != unit.evidence_revision or candidate.plan_revision != plan.plan_revision or candidate.plan_id != plan.plan_id:
        raise ValueError("candidate, Unit, and plan are stale")
    path = unit.primary_source_path
    raw = source if isinstance(source, bytes) else source.get(path) if isinstance(source, Mapping) and set(source) == {path} else None
    if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != candidate.source_hashes.get(path):
        raise ValueError("source bytes are stale for candidate")
    if governance != candidate.governance:
        raise ValueError("governance is stale for candidate")
    # Rebuild through the existing public constructor so a caller cannot
    # self-authenticate a forged governance/trust root by supplying a
    # self-consistent candidate and governance pair.
    from .body_construction import construct_generic_preserved_body
    expected = construct_generic_preserved_body(
        unit, source, governance, plan, signed_calibration,
        trust_policy_version=governance.trust_policy_version,
    )
    if candidate.to_dict() != expected.to_dict():
        raise ValueError("candidate is not derived from the trusted calibration")
    return {
        "candidate_id": candidate.candidate_id,
        "candidate_revision": candidate.candidate_revision,
        "body_sha256": candidate.body_sha256,
        "packet_revision": packet.packet_revision,
        "unit_id": unit.unit_id,
        "unit_revision": unit.evidence_revision,
        "unit_state_digest": plan.unit_state_digest,
        "source_identity": candidate.source_identity,
        "source_hashes": dict(candidate.source_hashes),
        "source_ranges": [_range_dict(value) for value in candidate.source_ranges],
        "retained_ranges": [_range_dict(value) for value in candidate.retained_ranges],
        "excluded_ranges": [_range_dict(value) for value in candidate.excluded_ranges],
        "plan_id": plan.plan_id,
        "plan_revision": plan.plan_revision,
        "governance_revision": governance.evidence_seal,
        "trust_policy_version": governance.trust_policy_version,
        "calibration_artifact_revision": governance.calibration_artifact_revision,
        "calibration_binding_revision": governance.calibration_binding_revision,
        "validator_version": GENERIC_BODY_REVIEW_VALIDATOR_VERSION,
        "validator_revision": GENERIC_BODY_REVIEW_VALIDATOR_REVISION,
    }


@dataclass(frozen=True)
class GenericBodyReviewBinding:
    schema_version: str
    review_contract: str
    review_kind: str
    reviewer_role: str
    reviewer_id: str
    human_signed: bool
    agent_authored: bool
    label: str
    candidate_id: str
    candidate_revision: str
    body_sha256: str
    packet_revision: str
    unit_id: str
    unit_revision: str
    unit_state_digest: str
    source_identity: str
    source_hashes: Mapping[str, str]
    source_ranges: tuple[Mapping[str, Any], ...]
    retained_ranges: tuple[Mapping[str, Any], ...]
    excluded_ranges: tuple[Mapping[str, Any], ...]
    plan_id: str
    plan_revision: str
    governance_revision: str
    trust_policy_version: str
    calibration_artifact_revision: str
    calibration_binding_revision: str
    validator_version: str
    validator_revision: str
    review_timestamp: str
    timestamp_kind: str
    binding_revision: str = ""

    @property
    def artifact_revision(self) -> str:
        return self.calibration_artifact_revision

    @property
    def binding_artifact_revision(self) -> str:
        return self.calibration_binding_revision

    def __post_init__(self) -> None:
        if self.schema_version != GENERIC_BODY_REVIEW_SCHEMA or self.review_contract != GENERIC_BODY_REVIEW_CONTRACT_VERSION or self.review_kind != "human_review":
            raise ValueError("invalid generic body review contract")
        if self.reviewer_role != "owner" or self.reviewer_id not in _OWNER_IDS or self.human_signed is not True or self.agent_authored is not False:
            raise ValueError("generic body review must be an owner human decision")
        if self.label != "pass":
            raise ValueError("generic body review label must be pass")
        for name in ("candidate_id", "candidate_revision", "body_sha256", "packet_revision", "unit_revision", "unit_state_digest", "plan_id", "plan_revision", "governance_revision", "calibration_artifact_revision", "calibration_binding_revision", "validator_revision"):
            if not isinstance(getattr(self, name), str) or not _HEX64.fullmatch(getattr(self, name)):
                raise ValueError(f"{name} must be a SHA-256")
        for name in ("unit_id", "source_identity", "trust_policy_version", "validator_version"):
            if not isinstance(getattr(self, name), str) or not getattr(self, name).strip():
                raise ValueError(f"{name} must be non-empty")
        if not isinstance(self.source_hashes, Mapping) or not self.source_hashes or any(not _HEX64.fullmatch(str(value)) for value in self.source_hashes.values()):
            raise ValueError("source_hashes must contain SHA-256 values")
        object.__setattr__(self, "source_hashes", _freeze(dict(self.source_hashes)))
        object.__setattr__(self, "source_ranges", _range_values(self.source_ranges))
        object.__setattr__(self, "retained_ranges", _range_values(self.retained_ranges))
        object.__setattr__(self, "excluded_ranges", _range_values(self.excluded_ranges))
        if self.timestamp_kind not in {"owner_decision_recorded_at", "binding_recorded_at"} or not isinstance(self.review_timestamp, str) or not self.review_timestamp.strip():
            raise ValueError("review timestamp kind is invalid")
        try:
            parsed = datetime.fromisoformat(self.review_timestamp)
        except ValueError as exc:
            raise ValueError("review timestamp must be ISO-8601") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError("review timestamp must include a timezone")
        expected = _hash(self.to_dict(include_revision=False))
        if self.binding_revision and self.binding_revision != expected:
            raise ValueError("binding_revision does not match fields")
        object.__setattr__(self, "binding_revision", expected)

    def to_dict(self, *, include_revision: bool = True) -> dict[str, Any]:
        data = {name: getattr(self, name) for name in _REVIEW_FIELDS if name != "binding_revision"}
        data["source_hashes"] = _thaw(self.source_hashes)
        data["source_ranges"] = [_thaw(value) for value in self.source_ranges]
        data["retained_ranges"] = [_thaw(value) for value in self.retained_ranges]
        data["excluded_ranges"] = [_thaw(value) for value in self.excluded_ranges]
        if include_revision:
            data["binding_revision"] = self.binding_revision
        return data


def bind_generic_body_review(candidate: GenericPreservedBodyCandidate, packet: GenericBodyReviewPacket, unit: KnowledgeUnit, source: bytes | Mapping[str, bytes], plan: BodyConstructionPlan, governance: GovernanceEvidence, *, signed_calibration: Any, label: str, review_timestamp: str, reviewer_id: str = "owner", reviewer_role: str = "owner", human_signed: bool = True, agent_authored: bool = False, timestamp_kind: str = "binding_recorded_at", existing: Sequence[GenericBodyReviewBinding] = ()) -> GenericBodyReviewBinding:
    base = _snapshot(candidate, packet, unit, source, plan, governance, signed_calibration)
    if any(not isinstance(item, GenericBodyReviewBinding) for item in existing):
        raise ValueError("existing reviews must be generic body review bindings")
    if any(item.candidate_id == base["candidate_id"] and item.candidate_revision == base["candidate_revision"] and item.packet_revision == base["packet_revision"] for item in existing):
        raise ValueError("duplicate generic body review")
    payload = {"schema_version": GENERIC_BODY_REVIEW_SCHEMA, "review_contract": GENERIC_BODY_REVIEW_CONTRACT_VERSION, "review_kind": "human_review", "reviewer_role": reviewer_role, "reviewer_id": reviewer_id, "human_signed": human_signed, "agent_authored": agent_authored, "label": label, **base, "review_timestamp": review_timestamp, "timestamp_kind": timestamp_kind}
    return GenericBodyReviewBinding(**payload, binding_revision=_hash(payload))


def is_generic_body_review_current(binding: GenericBodyReviewBinding, candidate: GenericPreservedBodyCandidate, packet: GenericBodyReviewPacket, unit: KnowledgeUnit, source: bytes | Mapping[str, bytes], plan: BodyConstructionPlan, governance: GovernanceEvidence, *, signed_calibration: Any, validator_version: str = GENERIC_BODY_REVIEW_VALIDATOR_VERSION, validator_revision: str = GENERIC_BODY_REVIEW_VALIDATOR_REVISION) -> bool:
    try:
        if not isinstance(binding, GenericBodyReviewBinding) or binding.validator_version != validator_version or binding.validator_revision != validator_revision:
            return False
        expected = {"schema_version": GENERIC_BODY_REVIEW_SCHEMA, "review_contract": GENERIC_BODY_REVIEW_CONTRACT_VERSION, "review_kind": "human_review", "reviewer_role": binding.reviewer_role, "reviewer_id": binding.reviewer_id, "human_signed": True, "agent_authored": False, "label": "pass", **_snapshot(candidate, packet, unit, source, plan, governance, signed_calibration), "review_timestamp": binding.review_timestamp, "timestamp_kind": binding.timestamp_kind}
        return binding.to_dict(include_revision=False) == expected and binding.binding_revision == _hash(expected)
    except (TypeError, ValueError, KeyError, AttributeError):
        return False


def generic_body_review_to_json(binding: GenericBodyReviewBinding) -> str:
    if not isinstance(binding, GenericBodyReviewBinding):
        raise TypeError("binding must be a GenericBodyReviewBinding")
    return json.dumps(binding.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def generic_body_review_from_dict(data: Mapping[str, Any]) -> GenericBodyReviewBinding:
    if not isinstance(data, Mapping) or set(data) != _REVIEW_FIELDS:
        raise ValueError("generic body review has missing or unknown fields")
    return GenericBodyReviewBinding(**dict(data))


def generic_body_review_from_json(data: str) -> GenericBodyReviewBinding:
    try:
        return generic_body_review_from_dict(json.loads(data))
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid generic body review JSON") from exc


__all__ = [
    "GENERIC_BODY_REVIEW_SCHEMA", "GENERIC_BODY_REVIEW_CONTRACT_VERSION", "GENERIC_BODY_REVIEW_VALIDATOR_VERSION", "GENERIC_BODY_REVIEW_VALIDATOR_RULES", "GENERIC_BODY_REVIEW_VALIDATOR_REVISION", "GenericBodyReviewBinding", "bind_generic_body_review", "is_generic_body_review_current", "generic_body_review_from_dict", "generic_body_review_from_json", "generic_body_review_to_json",
]
