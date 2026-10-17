"""Generic exact preservation driven by an explicit construction plan."""

from __future__ import annotations

import hashlib
import re
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from ach.surfaces.model import _canonical_bytes
from ach.surfaces import HashIdentity

from .body_model import BodyFidelity
from .body_plan import (
    CONTROLLED_REASON_REGISTRY,
    BodyConstructionPlan,
    GenericBodyReviewPacket,
    GenericPreservedBodyCandidate,
    GovernanceEvidence,
)
from .instruction_gate import classify_instruction, gate_instruction
from .model import ExcludedRange, KnowledgeUnit, Range, _thaw, unit_to_dict
from .source_gate import classify_source, gate_knowledge_unit
from .signed_calibration import SignedCalibration, SignedReviewItem
from .calibration_trust import NEW_TRUST_POLICY_VERSION, TRUST_POLICY_VERSION, get_trust_policy, _require_calibration_root

if TYPE_CHECKING:
    from .human_eligibility import CalibrationArtifactBundle

_RESIDUE_PATTERNS = (
    # Check role/protocol language without historical persona-name lists.
    r"\bdraft reviewer\b|\bresearch-chief-editor\b",
    # A bare platform is ordinary domain language.  Protocol context is
    # required before host/runtime/platform residue blocks preservation.
    r"\b(?:agent|subagent)[ \t]+(?:identity|persona)[ \t]+(?:instruction(?:s)?|protocol|rules?|contract)\b|\b(?:agent|subagent)[ \t]+role[ \t]+(?:instruction(?:s)?|protocol|rules?|contract)\b|\b(?:member[ \t-]+team|team[ \t-]+member|member|team)[ \t]+role[ \t]+(?:instruction(?:s)?|protocol|rules?|contract)\b",
    r"\brun[ \t]+on[ \t]+this[ \t]+(?:host|runtime)\b|\b(?:host[ \t/]runtime|runtime[ \t/]host)\b|\b(?:host|runtime|platform)[ \t-]+specific[ \t]+(?:(?:agent|subagent)[ \t]+)?(?:instruction(?:s)?|protocol|behavior|behaviour)\b",
    r"\b(?:handoff|hand-off)\b|\b(?:agent|subagent)[ \t]+(?:delegate|delegation|follow[- ]?up|lifecycle)[ \t]+(?:protocol|instruction(?:s)?|state)\b",
    r"\b(?:ui|user interface|menu|button|click|action|ask the user|request confirmation)\b",
    r"\b(?:as[ \t]+(?:described|mentioned|stated|noted)[ \t]+above|as[ \t]+previously[ \t]+(?:described|mentioned|stated|noted)|after[ \t]+completion[ \t]+(?:report[ \t]+back|handoff))\b|\breport(?:[ \t]+back)?[ \t]+to[ \t]+(?:the[ \t]+)?(?:(?:parent[ \t]+)?agent(?:[ \t]+team)?|subagent|team|worker)\b|\breport[ \t-]+back[ \t]+protocol\b",
    r"(?:代理|子代理)[ \t]*(?:身份|人设|角色)[ \t]*(?:指令|协议|规则|约定)|(?:成员[ \t-]*团队|团队[ \t-]*成员|成员|团队)[ \t]*角色[ \t]*(?:指令|协议|规则|约定)|(?:主机|运行时|平台)[ \t-]*特定[ \t]*(?:指令|协议|行为)|(?:代理|子代理)[ \t]*(?:调度|委派)|点击|请用户|你必须|界面|按钮|菜单|交接|输出协议|前述|上述|如上所述|如前所述|完成后报告给",
)


def canonical_unit_state_digest(unit: KnowledgeUnit) -> str:
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    return hashlib.sha256(_canonical_bytes(unit_to_dict(unit))).hexdigest()


def _source_bytes(unit: KnowledgeUnit, source: bytes | Mapping[str, bytes]) -> bytes:
    if isinstance(source, bytes):
        return source
    if isinstance(source, Mapping) and set(source) == {unit.primary_source_path} and isinstance(source[unit.primary_source_path], bytes):
        return source[unit.primary_source_path]
    raise ValueError("source bytes must provide exactly the unit source path")


def _lines(raw: bytes) -> list[str]:
    try:
        return raw.decode("utf-8").splitlines(keepends=True)
    except UnicodeDecodeError as exc:
        raise ValueError("source must be valid UTF-8") from exc


def _range_dict(value: Range | ExcludedRange) -> dict[str, Any]:
    data = {"relative_path": value.relative_path, "start_line": value.start_line, "end_line": value.end_line, "anchor": value.anchor}
    if isinstance(value, ExcludedRange):
        data["reason"] = value.reason
    return data


def _line_numbers(values: Sequence[Range | ExcludedRange]) -> set[int]:
    return {line for value in values for line in range(value.start_line, value.end_line + 1)}


def _validate_partition(source: Sequence[Range], retained: Sequence[Range], excluded: Sequence[ExcludedRange], line_count: int, source_hashes: Mapping[str, str] | None = None) -> None:
    source = tuple(source)
    retained = tuple(retained)
    excluded = tuple(excluded)
    all_items: tuple[Range | ExcludedRange, ...] = retained + excluded
    if not source:
        raise ValueError("source_ranges must be explicit and non-empty")
    if any(item.relative_path != source[0].relative_path for item in all_items + source):
        raise ValueError("all plan ranges must use one source path")
    if source_hashes is not None and set(source_hashes) != {source[0].relative_path}:
        raise ValueError("source_hashes must cover exactly the source path")
    source_lines, retained_lines, excluded_lines = _line_numbers(source), _line_numbers(retained), _line_numbers(excluded)
    source_ordered = sorted(source, key=lambda item: (item.start_line, item.end_line, item.anchor))
    if tuple(source) != tuple(source_ordered) or any(a.end_line >= b.start_line for a, b in zip(source_ordered, source_ordered[1:])):
        raise ValueError("source ranges must be ordered and non-overlapping")
    if any(item.start_line < 1 or item.end_line > line_count for item in all_items + source):
        raise ValueError("plan range is outside source bytes")
    if retained_lines & excluded_lines or retained_lines | excluded_lines != source_lines:
        raise ValueError("retained and excluded ranges must exactly partition source ranges")
    if tuple(retained) != tuple(sorted(retained, key=lambda item: (item.relative_path, item.start_line, item.end_line, item.anchor))):
        raise ValueError("retained ranges must be in canonical source order")
    if tuple(excluded) != tuple(sorted(excluded, key=lambda item: (item.relative_path, item.start_line, item.end_line, item.anchor, item.reason))):
        raise ValueError("excluded ranges must be in canonical source order")
    for base in source:
        members = [item for item in all_items if item.relative_path == base.relative_path and base.start_line <= item.start_line and item.end_line <= base.end_line]
        if any(item.relative_path != base.relative_path and base.start_line <= item.start_line <= base.end_line for item in all_items):
            raise ValueError("range crosses source files")
        ordered = sorted(members, key=lambda item: (item.start_line, item.end_line, item.anchor))
        if not ordered or ordered[0].start_line != base.start_line or ordered[-1].end_line != base.end_line:
            raise ValueError("each source segment must be completely partitioned")
        for item in ordered:
            if item.anchor != base.anchor:
                raise ValueError("plan range anchor does not match source range")
        if any(a.end_line >= b.start_line for a, b in zip(ordered, ordered[1:])):
            raise ValueError("plan ranges overlap")
        if any(a.end_line + 1 != b.start_line for a, b in zip(ordered, ordered[1:])):
            raise ValueError("plan ranges contain a gap")
    if any(item.reason not in CONTROLLED_REASON_REGISTRY for item in excluded):
        raise ValueError("excluded range reason is absent from the fixed production registry")




def generic_residue_findings(body: str) -> tuple[str, ...]:
    if not isinstance(body, str) or not body:
        raise ValueError("body must be non-empty text")
    return tuple(pattern for pattern in _RESIDUE_PATTERNS if re.search(pattern, body, re.IGNORECASE))


def context_independence_check(body: str) -> tuple[bool, tuple[str, ...]]:
    findings = generic_residue_findings(body)
    return not findings, findings


def _validate_calibration_root(value: SignedCalibration, policy: Mapping[str, Any]) -> None:
    """Validate an artifact against a separately configured code-owned root."""
    root = _require_calibration_root(policy["schema_version"])
    expected = {
        "artifact_revision": root["artifact_revision"],
        "packet_id": root["packet_id"],
        "original_packet_revision": root["packet_revision"],
        "schema_version": policy["schema_version"],
        "review_contract": policy["review_contract_version"],
        "item_count": root["item_count"],
        "human_signed": True,
        "review_kind": "human_review",
        "reviewer_role": "owner",
        "status": "signed",
    }
    if any(getattr(value, field) != expected_value for field, expected_value in expected.items()):
        raise ValueError("signed calibration does not match the trusted artifact root")
    if len(value.items) != root["item_count"] or any(
        item.packet_id != root["packet_id"]
        or item.human_signed is not True
        or item.review_kind != "human_review"
        or item.reviewer_role != "owner"
        or item.reviewer_id not in {"owner", "local_owner", "local-owner"}
        for item in value.items
    ):
        raise ValueError("signed calibration is incomplete or not owner reviewed")
    for item in value.items:
        versions = dict(item.all_versions)
        expected_versions = {
            "policy_version": policy["policy_version"],
            "treatment_version": policy["treatment_version"],
            "source_classifier_version": policy["source_classifier_version"],
            "source_gate_version": policy["source_gate_version"],
            "instruction_classifier_version": policy["instruction_classifier_version"],
            "instruction_gate_version": policy["instruction_gate_version"],
            "review_contract_version": policy["review_contract_version"],
        }
        if versions != expected_versions:
            raise ValueError("signed calibration item versions do not match the trusted policy")


def _validate_current_item(
    item: SignedReviewItem,
    unit: KnowledgeUnit,
    raw: bytes,
    source_gate: Any,
    instruction: Any,
    instruction_gate: Any,
    policy: Mapping[str, Any],
) -> None:
    expected = {
        "unit_id": unit.unit_id, "unit_revision": unit.evidence_revision,
        "source_hash": hashlib.sha256(raw).hexdigest(),
        "source_class": source_gate.source_class, "source_class_proof": source_gate.source_class_proof,
        "source_gate": source_gate.source_gate, "instruction_semantics": instruction.instruction_semantics,
        "instruction_classification_revision": instruction.evidence_revision,
        "instruction_gate": instruction_gate.instruction_gate,
        "observed_treatment": unit.treatment,
        "effective_eligibility": instruction_gate.effective_eligibility,
        "instruction_gate_version": instruction_gate.gate_version,
        "instruction_classifier_version": instruction.classifier_version,
        "source_gate_version": source_gate.gate_version,
        "source_classifier_version": source_gate.classifier_version,
        "policy_version": policy["policy_version"],
        "treatment_version": policy["treatment_version"],
        "review_contract_version": policy["review_contract_version"],
    }
    if any(getattr(item, key) != value for key, value in expected.items()):
        raise ValueError("signed calibration item is stale for current Unit/source/gates")
    if item.source_ranges != tuple(_range_dict(value) for value in unit.source_ranges):
        raise ValueError("signed calibration item ranges are stale")
    if (
        item.human_signed is not True
        or item.review_kind != "human_review"
        or item.reviewer_role != "owner"
        or item.reviewer_id not in {"owner", "local_owner", "local-owner"}
    ):
        raise ValueError("signed calibration item is not a current owner review")


def _make_governance_evidence(
    unit: KnowledgeUnit,
    raw: bytes,
    source_gate: Any,
    instruction: Any,
    instruction_gate: Any,
    *,
    artifact_revision: str,
    binding_revision: str,
    packet_id: str,
    packet_revision: str,
    trust_policy_version: str,
    signed_item: Mapping[str, Any],
) -> GovernanceEvidence:
    provenance = {
        "evidence_kind": "current_governance",
        "unit_id": unit.unit_id,
        "unit_revision": unit.evidence_revision,
        "source_hash": hashlib.sha256(raw).hexdigest(),
        "source_gate_revision": source_gate.gate_revision,
        "instruction_gate_revision": instruction_gate.gate_revision,
        "artifact_identity": {"artifact_revision": artifact_revision, "binding_revision": binding_revision},
        "trust_policy_version": trust_policy_version,
        "calibration_packet_id": packet_id,
        "calibration_packet_revision": packet_revision,
        "signed_item": dict(signed_item),
    }
    payload = {
        "source_class": source_gate.source_class, "source_class_proof": source_gate.source_class_proof,
        "source_gate": source_gate.source_gate, "source_gate_revision": source_gate.gate_revision,
        "instruction_semantics": instruction.instruction_semantics,
        "instruction_classification_revision": instruction.evidence_revision,
        "instruction_gate": instruction_gate.instruction_gate, "instruction_gate_revision": instruction_gate.gate_revision,
        "calibration_artifact_revision": artifact_revision, "calibration_binding_revision": binding_revision,
        "trust_policy_version": trust_policy_version,
        "calibration_packet_id": packet_id, "calibration_packet_revision": packet_revision,
        "provenance": provenance,
    }
    return GovernanceEvidence(**payload, evidence_seal=hashlib.sha256(_canonical_bytes(payload)).hexdigest())


def build_governance_evidence(
    unit: KnowledgeUnit,
    source: bytes | Mapping[str, bytes],
    signed_calibration: SignedCalibration | CalibrationArtifactBundle,
    *,
    trust_policy_version: str = TRUST_POLICY_VERSION,
) -> GovernanceEvidence:
    """Build governance from current gates and the code-owned calibration root."""
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    policy = get_trust_policy(trust_policy_version)
    if not isinstance(signed_calibration, SignedCalibration):
        from .human_eligibility import (
            BodyConstructionEligibility,
            CalibrationArtifactBundle,
            assess_body_construction_eligibility,
        )
        if not isinstance(signed_calibration, CalibrationArtifactBundle):
            raise TypeError("signed_calibration must be SignedCalibration or CalibrationArtifactBundle")
        if trust_policy_version != NEW_TRUST_POLICY_VERSION:
            raise ValueError("CalibrationArtifactBundle requires the C4.2 human calibration policy")
        raw = _source_bytes(unit, source)
        assessment = assess_body_construction_eligibility(
            unit, raw, signed_calibration, trust_policy_version=trust_policy_version
        )
        if assessment.status != BodyConstructionEligibility.ELIGIBLE.value or len(assessment.human_calibrations) != 1:
            raise ValueError(f"human eligibility does not permit construction: {assessment.status}")
        record = assessment.human_calibrations[0]
        source_classification = classify_source(unit)
        source_gate = gate_knowledge_unit(unit, classification=source_classification)
        instruction = classify_instruction(unit, raw)
        instruction_gate = gate_instruction(unit, source=raw, classification=instruction, source_gate=source_gate)
        return _make_governance_evidence(
            unit, raw, source_gate, instruction, instruction_gate,
            artifact_revision=record.artifact_revision, binding_revision=record.binding_revision,
            packet_id=record.packet_id, packet_revision=record.packet_revision,
            trust_policy_version=trust_policy_version,
            signed_item={"unit_id": record.unit_id, "unit_revision": record.unit_revision,
                         "source_hash": record.source_hash, "source_ranges": list(record.source_ranges),
                         "human_label": record.original_human_label,
                         "normalized_decision": record.normalized_decision,
                         "binding_revision": record.binding_revision, "trust_root": record.trust_root},
        )
    if trust_policy_version != TRUST_POLICY_VERSION:
        raise ValueError("SignedCalibration is accepted only by the legacy generic trust policy")
    _validate_calibration_root(signed_calibration, policy)
    raw = _source_bytes(unit, source)
    source_classification = classify_source(unit)
    source_gate = gate_knowledge_unit(unit, classification=source_classification)
    instruction = classify_instruction(unit, raw)
    instruction_gate = gate_instruction(unit, source=raw, classification=instruction, source_gate=source_gate)
    matches = [candidate for candidate in signed_calibration.items if candidate.unit_id == unit.unit_id]
    if len(matches) != 1:
        raise ValueError("signed calibration must contain exactly one current Unit item")
    item = matches[0]
    _validate_current_item(item, unit, raw, source_gate, instruction, instruction_gate, policy)
    artifact_revision = signed_calibration.artifact_revision
    binding_revision = item.binding_revision
    return _make_governance_evidence(
        unit, raw, source_gate, instruction, instruction_gate,
        artifact_revision=artifact_revision, binding_revision=binding_revision,
        packet_id=signed_calibration.packet_id, packet_revision=signed_calibration.original_packet_revision,
        trust_policy_version=trust_policy_version, signed_item=item.to_dict(),
    )


governance_evidence_for = build_governance_evidence
derive_governance_evidence = build_governance_evidence


def _validate_governance_evidence(
    unit: KnowledgeUnit,
    raw: bytes,
    governance: GovernanceEvidence,
    signed_calibration: SignedCalibration | CalibrationArtifactBundle,
    *,
    trust_policy_version: str = TRUST_POLICY_VERSION,
) -> None:
    if not isinstance(governance, GovernanceEvidence):
        raise TypeError("governance must be GovernanceEvidence")
    expected = build_governance_evidence(
        unit, raw, signed_calibration, trust_policy_version=trust_policy_version
    )
    if governance != expected:
        raise ValueError("governance evidence is stale or not derived from the trusted calibration")


def _candidate_id(plan: BodyConstructionPlan, body_hash: str) -> str:
    return hashlib.sha256(_canonical_bytes({"plan_id": plan.plan_id, "plan_revision": plan.plan_revision, "body_sha256": body_hash})).hexdigest()


def _candidate_gate(unit: KnowledgeUnit, body: str):
    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    lines = body.splitlines()
    path = unit.primary_source_path
    inventory = hashlib.sha256(_canonical_bytes([{"path": path, "sha256": body_hash}])).hexdigest()
    snapshot = dict(_thaw(unit.provenance_snapshot))
    snapshot["body"] = {"sha256": inventory, "state": "complete", "reason": None}
    shadow = replace(
        unit, source_ranges=(Range(path, 1, max(1, len(lines)), "candidate-body"),),
        retained_ranges=(Range(path, 1, max(1, len(lines)), "candidate-body"),), excluded_ranges=(),
        source_file_hashes={path: HashIdentity(body_hash, "complete")}, provenance_snapshot=snapshot,
    )
    classification = classify_instruction(shadow, body)
    return gate_instruction(shadow, source=body, classification=classification)


def construct_generic_preserved_body(
    unit: KnowledgeUnit,
    source: bytes | Mapping[str, bytes],
    governance: GovernanceEvidence,
    plan: BodyConstructionPlan,
    signed_calibration: SignedCalibration | CalibrationArtifactBundle,
    *,
    trust_policy_version: str = TRUST_POLICY_VERSION,
) -> GenericPreservedBodyCandidate:
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    if not isinstance(plan, BodyConstructionPlan) or not isinstance(governance, GovernanceEvidence):
        raise TypeError("plan and governance are required")
    from .human_eligibility import CalibrationArtifactBundle
    if not isinstance(signed_calibration, (SignedCalibration, CalibrationArtifactBundle)):
        raise TypeError("signed_calibration must be SignedCalibration or CalibrationArtifactBundle")
    if (plan.unit_id, plan.unit_revision, plan.unit_state_digest, plan.source_identity) != (unit.unit_id, unit.evidence_revision, canonical_unit_state_digest(unit), unit.source_identity):
        raise ValueError("construction plan is stale for the current Unit")
    if tuple(_range_dict(value) for value in plan.source_ranges) != tuple(_range_dict(value) for value in unit.source_ranges):
        raise ValueError("construction plan source ranges are stale for the current Unit")
    raw = _source_bytes(unit, source)
    path, source_hash = unit.primary_source_path, hashlib.sha256(raw).hexdigest()
    proof = unit.source_file_hashes.get(path)
    proof_sha = proof.get("sha256") if isinstance(proof, Mapping) else getattr(proof, "sha256", None)
    proof_state = proof.get("state") if isinstance(proof, Mapping) else getattr(proof, "state", None)
    if proof_state != "complete" or proof_sha != source_hash or plan.source_hashes.get(path) != source_hash:
        raise ValueError("source bytes or source plan hash is stale")
    lines = _lines(raw)
    _validate_partition(plan.source_ranges, plan.retained_ranges, plan.excluded_ranges, len(lines), plan.source_hashes)
    _validate_governance_evidence(
        unit, raw, governance, signed_calibration,
        trust_policy_version=trust_policy_version,
    )
    core_fields = (
        "source_class", "source_class_proof", "source_gate", "source_gate_revision",
        "instruction_semantics", "instruction_classification_revision", "instruction_gate",
        "instruction_gate_revision", "calibration_artifact_revision", "calibration_binding_revision",
    )
    if any(getattr(governance, field) != getattr(plan, field) for field in core_fields if field in {"source_class", "source_class_proof", "source_gate_revision", "instruction_classification_revision", "instruction_gate_revision", "calibration_artifact_revision", "calibration_binding_revision"}):
        raise ValueError("governance evidence does not match the plan's expected binding")
    body = "".join(line for item in plan.retained_ranges for line in lines[item.start_line - 1:item.end_line])
    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    independent, findings = context_independence_check(body)
    candidate_gate = _candidate_gate(unit, body)
    fidelity = BodyFidelity(
        retained_source_lines=sum(item.end_line - item.start_line + 1 for item in plan.retained_ranges),
        candidate_source_lines=len(body.splitlines()), exact_line_match_count=len(body.splitlines()), modified_line_count=0,
        added_line_count=0, removed_line_count=sum(item.end_line - item.start_line + 1 for item in plan.excluded_ranges), fidelity_ratio=1.0,
    )
    candidate = GenericPreservedBodyCandidate(
        candidate_id=_candidate_id(plan, body_hash), plan_id=plan.plan_id, plan_revision=plan.plan_revision,
        unit_id=unit.unit_id, unit_revision=unit.evidence_revision, unit_state_digest=plan.unit_state_digest,
        source_identity=unit.source_identity, source_hashes={path: source_hash}, source_ranges=plan.source_ranges,
        retained_ranges=plan.retained_ranges, excluded_ranges=plan.excluded_ranges, body_text=body, body_sha256=body_hash,
        governance=governance, context_independent=independent, context_findings=findings,
        construction_status="requires_plan_revision" if findings or candidate_gate.instruction_gate != "pass_through" else "constructed",
        fidelity=fidelity,
        provenance={"plan_id": plan.plan_id, "plan_revision": plan.plan_revision, "source_identity": unit.source_identity, "source_hashes": {path: source_hash}, "governance": governance.to_dict(), "candidate_instruction_gate": candidate_gate.to_dict()},
    )
    return candidate


def derive_generic_body_review_packet(candidate: GenericPreservedBodyCandidate) -> GenericBodyReviewPacket:
    if not isinstance(candidate, GenericPreservedBodyCandidate):
        raise TypeError("candidate must be a GenericPreservedBodyCandidate")
    return GenericBodyReviewPacket(
        candidate_id=candidate.candidate_id, plan_id=candidate.plan_id, plan_revision=candidate.plan_revision,
        candidate_body=candidate.body_text, body_sha256=candidate.body_sha256,
        source_ranges=tuple(_range_dict(v) for v in candidate.source_ranges), retained_ranges=tuple(_range_dict(v) for v in candidate.retained_ranges), excluded_ranges=tuple(_range_dict(v) for v in candidate.excluded_ranges), governance=candidate.governance, context_independent=candidate.context_independent, context_findings=candidate.context_findings,
        fidelity=candidate.fidelity, provenance=candidate.provenance,
    )


def validate_generic_preserved_body_candidate(
    candidate: GenericPreservedBodyCandidate,
    unit: KnowledgeUnit,
    source: bytes | Mapping[str, bytes],
    governance: GovernanceEvidence,
    plan: BodyConstructionPlan,
    signed_calibration: SignedCalibration,
    *,
    trust_policy_version: str = TRUST_POLICY_VERSION,
) -> GenericPreservedBodyCandidate:
    """Validate a serialized candidate by rebuilding it from external inputs."""
    if not isinstance(candidate, GenericPreservedBodyCandidate):
        raise TypeError("candidate must be a GenericPreservedBodyCandidate")
    expected = construct_generic_preserved_body(
        unit, source, governance, plan, signed_calibration,
        trust_policy_version=trust_policy_version,
    )
    if candidate.to_dict() != expected.to_dict():
        raise ValueError("candidate is not the external reconstruction")
    return candidate


def validate_generic_body_review_packet(
    packet: GenericBodyReviewPacket,
    candidate: GenericPreservedBodyCandidate,
    unit: KnowledgeUnit,
    source: bytes | Mapping[str, bytes],
    governance: GovernanceEvidence,
    plan: BodyConstructionPlan,
    signed_calibration: SignedCalibration,
    *,
    trust_policy_version: str = TRUST_POLICY_VERSION,
) -> GenericBodyReviewPacket:
    if not isinstance(packet, GenericBodyReviewPacket):
        raise TypeError("packet must be a GenericBodyReviewPacket")
    validate_generic_preserved_body_candidate(
        candidate, unit, source, governance, plan,
        signed_calibration=signed_calibration,
        trust_policy_version=trust_policy_version,
    )
    if packet != derive_generic_body_review_packet(candidate):
        raise ValueError("packet is not derived from the external candidate")
    return packet


def reconstruct_generic_preserved_body(candidate: GenericPreservedBodyCandidate, source: bytes | Mapping[str, bytes]) -> str:
    if not isinstance(candidate, GenericPreservedBodyCandidate):
        raise TypeError("candidate must be a GenericPreservedBodyCandidate")
    if not candidate.source_ranges:
        raise ValueError("candidate source ranges are required")
    path = candidate.source_ranges[0].relative_path
    raw = source if isinstance(source, bytes) else source[path] if isinstance(source, Mapping) and set(source) == {path} else None
    if not isinstance(raw, bytes) or hashlib.sha256(raw).hexdigest() != candidate.source_hashes.get(path):
        raise ValueError("source bytes do not match candidate provenance")
    lines = _lines(raw)
    _validate_partition(candidate.source_ranges, candidate.retained_ranges, candidate.excluded_ranges, len(lines), candidate.source_hashes)
    body = "".join(line for item in candidate.retained_ranges for line in lines[item.start_line - 1:item.end_line])
    if body != candidate.body_text or hashlib.sha256(body.encode("utf-8")).hexdigest() != candidate.body_sha256:
        raise ValueError("candidate reconstruction does not match body hash")
    return body


def is_generic_preserved_body_current(candidate: GenericPreservedBodyCandidate, unit: KnowledgeUnit, source: bytes | Mapping[str, bytes], governance: GovernanceEvidence, plan: BodyConstructionPlan, signed_calibration: SignedCalibration, *, trust_policy_version: str = TRUST_POLICY_VERSION) -> bool:
    try:
        if (
            candidate.construction_status != "constructed"
            or not candidate.context_independent
            or candidate.governance.source_gate != "pass_through"
            or candidate.governance.instruction_gate != "pass_through"
        ):
            return False
        return candidate.to_dict() == construct_generic_preserved_body(unit, source, governance, plan, signed_calibration, trust_policy_version=trust_policy_version).to_dict()
    except (TypeError, ValueError, KeyError, IndexError):
        return False


construct_preserved_body = construct_generic_preserved_body
reconstruct_preserved_body = reconstruct_generic_preserved_body
is_preserved_body_current = is_generic_preserved_body_current
construct_body = construct_generic_preserved_body
is_body_current = is_generic_preserved_body_current

__all__ = ["canonical_unit_state_digest", "context_independence_check", "generic_residue_findings", "build_governance_evidence", "governance_evidence_for", "derive_governance_evidence", "construct_generic_preserved_body", "construct_preserved_body", "construct_body", "derive_generic_body_review_packet", "validate_generic_preserved_body_candidate", "validate_generic_body_review_packet", "reconstruct_generic_preserved_body", "reconstruct_preserved_body", "is_generic_preserved_body_current", "is_preserved_body_current", "is_body_current"]
