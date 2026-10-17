"""Deterministic source provenance classification and treatment gates for C3.

The classifier consumes an already materialized :class:`KnowledgeUnit`.  It does
not inspect the filesystem and the gate never changes the C2 treatment value.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal, Mapping

from ach.surfaces.model import _canonical_bytes, _freeze, _thaw

from .model import KnowledgeUnit

SourceClass = Literal[
    "primary_body", "payload_agent_body", "payload_skill_body",
    "payload_documentation", "unknown_source_class",
]
SOURCE_CLASSES = frozenset({
    "primary_body", "payload_agent_body", "payload_skill_body",
    "payload_documentation", "unknown_source_class",
})
CLASSIFIER_VERSION = "c3-source-class-1"
GATE_VERSION = "c3-source-gate-1"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _hash_record(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return {"sha256": value.get("sha256"), "state": value.get("state"), "reason": value.get("reason")}
    return {"sha256": getattr(value, "sha256", None), "state": getattr(value, "state", None), "reason": getattr(value, "reason", None)}


def _payload_snapshot(unit: KnowledgeUnit) -> Mapping[str, Any]:
    value = unit.provenance_snapshot.get("payload", {})
    return value if isinstance(value, Mapping) else {}


def _path_evidence(unit: KnowledgeUnit) -> dict[str, Any]:
    payload = _payload_snapshot(unit)
    raw_paths = payload.get("relative_paths", ())
    paths = sorted({item for item in raw_paths if isinstance(item, str)}) if isinstance(raw_paths, (list, tuple)) else []
    source_hash = unit.source_file_hashes.get(unit.primary_source_path)
    body = unit.provenance_snapshot.get("body", {})
    return {
        "source_identity": unit.source_identity,
        "primary_source_path": unit.primary_source_path,
        "source_file_hash": _hash_record(source_hash),
        "body_hash": _hash_record(body),
        "payload_presence": payload.get("presence"),
        "payload_relative_paths": paths,
        "provenance_completeness": unit.provenance_snapshot.get("completeness"),
        "unit_evidence_revision": unit.evidence_revision,
    }


def _classify(unit: KnowledgeUnit) -> tuple[SourceClass, dict[str, Any]]:
    path = unit.primary_source_path
    evidence = _path_evidence(unit)
    payload_paths = set(evidence["payload_relative_paths"])
    source_hash = evidence["source_file_hash"]
    body_hash = evidence["body_hash"]
    complete = (
        source_hash["state"] == "complete"
        and isinstance(source_hash["sha256"], str)
        and _HEX64.fullmatch(source_hash["sha256"]) is not None
    )
    payload_proven = path in payload_paths

    # Nested markers win over a basename such as SKILL.md.  A payload marker
    # without a complete C1 snapshot is intentionally conservative.
    if path.startswith("payload/agents/") and path.endswith(".md"):
        if complete and payload_proven:
            return "payload_agent_body", evidence
        return "unknown_source_class", evidence | {"conflict": "agent_path_without_payload_proof"}
    if path.startswith("payload/skills/") and path.endswith("/SKILL.md"):
        if complete and payload_proven:
            return "payload_skill_body", evidence
        return "unknown_source_class", evidence | {"conflict": "skill_path_without_payload_proof"}
    if path.startswith("payload/") and (path.rsplit("/", 1)[-1].casefold() == "readme.md" or "/docs/" in f"/{path.casefold()}"):
        if complete and payload_proven:
            return "payload_documentation", evidence
        return "unknown_source_class", evidence | {"conflict": "documentation_path_without_payload_proof"}

    # C1 body is an inventory hash, not the Unit file hash.  A single root body
    # can be proved from the local file hash; a multi-body inventory cannot.
    if "/" not in path and path.casefold() in {"playbook.md", "skill.md"}:
        body_sha = body_hash.get("sha256")
        inventory = [{"path": path, "sha256": source_hash["sha256"]}]
        if complete and body_hash.get("state") in {"complete", "partial"} and body_sha == _hash(inventory):
            return "primary_body", evidence
        return "unknown_source_class", evidence | {"conflict": "primary_body_without_body_proof"}
    return "unknown_source_class", evidence | {"conflict": "no_reliable_source_marker"}


def _gate_values(source_class: SourceClass, treatment: str) -> tuple[str, str]:
    gate = "pass_through" if source_class == "primary_body" else "review_required"
    if treatment == "preserve_candidate":
        eligibility = "eligible_for_automatic_preserve" if source_class == "primary_body" else "blocked_from_automatic_preserve"
    else:
        eligibility = "not_preserve_candidate"
    return gate, eligibility


@dataclass(frozen=True)
class SourceClassification:
    source_class: SourceClass
    classifier_version: str
    evidence: Mapping[str, Any]
    evidence_revision: str

    def __post_init__(self) -> None:
        if self.source_class not in SOURCE_CLASSES:
            raise ValueError("unknown source class")
        if not isinstance(self.classifier_version, str) or not self.classifier_version.strip():
            raise ValueError("classifier_version must be non-empty")
        frozen = _freeze(self.evidence)
        expected = _hash({"source_class": self.source_class, "classifier_version": self.classifier_version, "evidence": _thaw(frozen)})
        if not isinstance(self.evidence_revision, str) or not _HEX64.fullmatch(self.evidence_revision) or self.evidence_revision != expected:
            raise ValueError("source classification evidence_revision does not match evidence")
        object.__setattr__(self, "evidence", frozen)

    @property
    def class_proof(self) -> str:
        return self.evidence_revision

    def to_dict(self) -> dict[str, Any]:
        return {"source_class": self.source_class, "classifier_version": self.classifier_version, "evidence": _thaw(self.evidence), "evidence_revision": self.evidence_revision}


def classify_source(unit: KnowledgeUnit, *, classifier_version: str = CLASSIFIER_VERSION) -> SourceClassification:
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    source_class, evidence = _classify(unit)
    return SourceClassification(source_class, classifier_version, evidence, _hash({"source_class": source_class, "classifier_version": classifier_version, "evidence": evidence}))


@dataclass(frozen=True)
class SourceGateResult:
    unit_id: str
    unit_revision: str
    treatment: str
    source_class: SourceClass
    source_class_proof: str
    source_gate: Literal["pass_through", "review_required"]
    effective_eligibility: str
    classifier_version: str
    gate_version: str
    gate_revision: str

    def __post_init__(self) -> None:
        if not isinstance(self.unit_id, str) or not self.unit_id:
            raise ValueError("unit_id must be non-empty")
        if not isinstance(self.treatment, str) or self.treatment not in {"preserve_candidate", "advisory_candidate", "defer", "unknown"}:
            raise ValueError("invalid treatment")
        if not isinstance(self.classifier_version, str) or not self.classifier_version.strip() or not isinstance(self.gate_version, str) or not self.gate_version.strip():
            raise ValueError("gate versions must be non-empty")
        if not _HEX64.fullmatch(self.unit_revision or "") or not _HEX64.fullmatch(self.source_class_proof or ""):
            raise ValueError("gate revisions must be SHA-256 values")
        if self.source_class not in SOURCE_CLASSES or self.source_gate not in {"pass_through", "review_required"}:
            raise ValueError("invalid source gate fields")
        if (self.source_gate, self.effective_eligibility) != _gate_values(self.source_class, self.treatment):
            raise ValueError("source gate semantics do not match source class and treatment")
        expected = _hash(self._revision_payload())
        if self.gate_revision != expected:
            raise ValueError("gate_revision does not match fields")

    def _revision_payload(self) -> dict[str, Any]:
        return {"unit_id": self.unit_id, "unit_revision": self.unit_revision, "treatment": self.treatment, "source_class": self.source_class, "source_class_proof": self.source_class_proof, "source_gate": self.source_gate, "effective_eligibility": self.effective_eligibility, "classifier_version": self.classifier_version, "gate_version": self.gate_version}

    def to_dict(self) -> dict[str, Any]:
        return self._revision_payload() | {"gate_revision": self.gate_revision}


def gate_knowledge_unit(unit: KnowledgeUnit, classification: SourceClassification | None = None, *, classifier_version: str = CLASSIFIER_VERSION, gate_version: str = GATE_VERSION) -> SourceGateResult:
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    current = classify_source(unit, classifier_version=classifier_version)
    if classification is not None and classification != current:
        raise ValueError("source classification is not derived from the current unit")
    source_class = current.source_class
    source_gate, eligibility = _gate_values(source_class, unit.treatment)
    payload = {"unit_id": unit.unit_id, "unit_revision": unit.evidence_revision, "treatment": unit.treatment, "source_class": source_class, "source_class_proof": current.class_proof, "source_gate": source_gate, "effective_eligibility": eligibility, "classifier_version": current.classifier_version, "gate_version": gate_version}
    return SourceGateResult(**payload, gate_revision=_hash(payload))




def source_gate_to_json(result: SourceGateResult) -> str:
    if not isinstance(result, SourceGateResult):
        raise TypeError("result must be a SourceGateResult")
    return json.dumps(result.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def source_gate_from_json(data: str) -> SourceGateResult:
    try:
        parsed = json.loads(data)
        if not isinstance(parsed, Mapping) or set(parsed) != {"unit_id", "unit_revision", "treatment", "source_class", "source_class_proof", "source_gate", "effective_eligibility", "classifier_version", "gate_version", "gate_revision"}:
            raise ValueError("source gate JSON has missing or unknown fields")
        result = SourceGateResult(**parsed)
        expected_gate, expected_eligibility = _gate_values(result.source_class, result.treatment)
        if (result.source_gate, result.effective_eligibility) != (expected_gate, expected_eligibility):
            raise ValueError("source gate semantics do not match source class and treatment")
        return result
    except (TypeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("invalid source gate JSON") from exc
