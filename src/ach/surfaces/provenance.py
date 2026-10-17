"""Provenance hashing and evidence invalidation for C1 surfaces."""

from __future__ import annotations

import hashlib
import json
from typing import Mapping

from .model import (
    Evidence,
    HashIdentity,
    PayloadIdentity,
    Provenance,
    Surface,
    _canonical_bytes,
    _hash_to_dict,
    _location_to_dict,
    _thaw,
)


def _revision_input(surface: Surface) -> dict[str, object]:
    """Build the revision input while intentionally excluding stored revisions."""

    return {
        "boundary": {
            "admission_assessment": {
                "reason": surface.boundary.admission_assessment.reason,
                "state": surface.boundary.admission_assessment.state,
            },
            "compatibility_assessment": {
                "reason": surface.boundary.compatibility_assessment.reason,
                "state": surface.boundary.compatibility_assessment.state,
            },
            "runtime_verification_required": surface.boundary.runtime_verification_required,
            "safety_assessment": {
                "reason": surface.boundary.safety_assessment.reason,
                "state": surface.boundary.safety_assessment.state,
            },
        },
        "errors": [
            {"code": error.code, "reason": error.reason, "source_location": _location_to_dict(error.source_location)}
            for error in surface.errors
        ],
        "evidence": [
            {
                "certainty": evidence.certainty,
                "descriptor": _thaw(evidence.descriptor),
                "evidence_location": _location_to_dict(evidence.evidence_location),
                "evidence_type": evidence.evidence_type,
                "state": evidence.state,
            }
            for evidence in surface.evidence
        ],
        "identity": {
            "capability_key": surface.identity.capability_key,
            "capability_type": surface.identity.capability_type,
            "source_identity": surface.identity.source_identity,
            "source_location": _location_to_dict(surface.identity.source_location),
            "source_path": surface.identity.source_path,
            "surface_id": surface.identity.surface_id,
            "surface_kind": surface.identity.surface_kind,
        },
        "payload": _thaw(surface.payload),
        "provenance": {
            "body": _hash_to_dict(surface.provenance.body),
            "completeness": surface.provenance.completeness,
            "extractor_version": surface.provenance.extractor_version,
            "package": _hash_to_dict(surface.provenance.package),
            "payload": {
                "hash": _hash_to_dict(surface.provenance.payload.hash),
                "presence": surface.provenance.payload.presence,
                "relative_paths": list(surface.provenance.payload.relative_paths),
            },
            "policy_version": surface.provenance.policy_version,
            "source_revision": {
                "reason": surface.provenance.source_revision.reason,
                "state": surface.provenance.source_revision.state,
                "value": surface.provenance.source_revision.value,
            },
        },
    }


def evidence_revision(surface: Surface) -> str:
    return hashlib.sha256(_canonical_bytes(_revision_input(surface))).hexdigest()


def _same_hash(left: HashIdentity, right: HashIdentity) -> bool:
    return left.state == right.state and left.sha256 == right.sha256


def _current_hash(current: Mapping[str, HashIdentity], *names: str) -> HashIdentity | None:
    for name in names:
        value = current.get(name)
        if value is not None:
            return value
    return None


def is_evidence_current(
    surface: Surface,
    *,
    current_provenance: Provenance,
    current_input_hashes: Mapping[str, HashIdentity],
) -> bool:
    """Return true only when all required current inputs match the saved evidence."""

    # A matching incomplete snapshot is still unsafe to reuse: the missing
    # inventory could contain the very input that changes this surface.
    if surface.provenance.completeness != "complete" or current_provenance.completeness != "complete":
        return False
    if surface.errors:
        return False
    if surface.provenance.extractor_version != current_provenance.extractor_version:
        return False
    if surface.provenance.policy_version != current_provenance.policy_version:
        return False
    if surface.provenance.source_revision != current_provenance.source_revision:
        return False
    if surface.provenance.payload != current_provenance.payload:
        return False
    if not _same_hash(surface.provenance.package, current_provenance.package):
        return False
    if not _same_hash(surface.provenance.body, current_provenance.body):
        return False
    package = _current_hash(current_input_hashes, "package", "package_sha256")
    body = _current_hash(current_input_hashes, "body", "body_sha256")
    if package is None or body is None:
        return False
    if not _same_hash(surface.provenance.package, package) or not _same_hash(surface.provenance.body, body):
        return False
    if surface.provenance.payload.presence == "present":
        payload = _current_hash(current_input_hashes, "payload", "payload_sha256")
        if payload is None or not _same_hash(surface.provenance.payload.hash, payload):
            return False
    expected = evidence_revision(surface)
    return all(isinstance(item, Evidence) and item.evidence_revision == expected for item in surface.evidence)
