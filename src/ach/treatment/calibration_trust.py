"""Code owned trust roots for calibration governance.

The public registry is empty and contains no historical owner approvals.
Generic schema and version constraints remain separate from root data.  Adding or changing a policy is a code change and therefore
requires the normal review and versioning path.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any, Mapping

from .engine import POLICY_VERSION, TREATMENT_VERSION
from .human_review import HUMAN_REVIEW_CONTRACT_VERSION
from .instruction_gate import (
    CLASSIFIER_VERSION as INSTRUCTION_CLASSIFIER_VERSION,
    GATE_VERSION as INSTRUCTION_GATE_VERSION,
)
from .signed_calibration import SIGNED_CALIBRATION_SCHEMA
from .source_gate import (
    CLASSIFIER_VERSION as SOURCE_CLASSIFIER_VERSION,
    GATE_VERSION as SOURCE_GATE_VERSION,
)

# Version 2 removes inherited historical approvals without changing validators.
TRUST_POLICY_VERSION = "c4.1-generic-governance-trust-2"
CURRENT_TRUST_POLICY_VERSION = TRUST_POLICY_VERSION
NEW_TRUST_POLICY_VERSION = "c4.2-human-calibration-trust-2"

# Compatibility names are empty, immutable data, not approval authorities.
# Framework installations do not inherit the original owner's calibration.
C31_CALIBRATION_ROOT: Mapping[str, Any] = MappingProxyType({})
C42_CALIBRATION_ROOT: Mapping[str, Any] = MappingProxyType({})
TRUSTED_CALIBRATION_ROOTS: tuple[Mapping[str, Any], ...] = ()

# Generic contract/version constraints are separate from artifact identities.
_TRUST_POLICY = MappingProxyType({
    "schema_version": SIGNED_CALIBRATION_SCHEMA,
    "review_contract_version": HUMAN_REVIEW_CONTRACT_VERSION,
    "policy_version": POLICY_VERSION,
    "treatment_version": TREATMENT_VERSION,
    "source_classifier_version": SOURCE_CLASSIFIER_VERSION,
    "source_gate_version": SOURCE_GATE_VERSION,
    "instruction_classifier_version": INSTRUCTION_CLASSIFIER_VERSION,
    "instruction_gate_version": INSTRUCTION_GATE_VERSION,
    "calibration_roots": TRUSTED_CALIBRATION_ROOTS,
})
_C42_TRUST_POLICY = MappingProxyType({
    **dict(_TRUST_POLICY),
    "trust_policy_version": NEW_TRUST_POLICY_VERSION,
})
TRUST_POLICY_REGISTRY: Mapping[str, Mapping[str, Any]] = MappingProxyType({
    TRUST_POLICY_VERSION: _TRUST_POLICY,
    NEW_TRUST_POLICY_VERSION: _C42_TRUST_POLICY,
})


def _require_calibration_root(schema_version: str) -> Mapping[str, Any]:
    """Read code-owned root data; callers cannot provide or register roots.

    No roots ship in the public framework. Missing or ambiguous roots fail
    closed before any artifact fields are inspected. Adding roots would need
    a separately reviewed code change, not package input or a runtime flag.
    """
    roots = tuple(root for root in TRUSTED_CALIBRATION_ROOTS
                  if root.get("schema_version") == schema_version)
    if not roots:
        raise ValueError(f"no trusted calibration root configured for {schema_version}")
    if len(roots) != 1:
        raise ValueError(f"ambiguous trusted calibration roots for {schema_version}")
    return roots[0]


def get_trust_policy(version: str) -> Mapping[str, Any]:
    """Return the immutable policy for ``version`` or fail closed."""
    if not isinstance(version, str) or not version.strip():
        raise ValueError("trust_policy_version must be a non-empty string")
    try:
        return TRUST_POLICY_REGISTRY[version]
    except KeyError as exc:
        raise ValueError(f"unknown trust_policy_version: {version!r}") from exc


lookup_trust_policy = get_trust_policy


__all__ = [
    "TRUST_POLICY_VERSION",
    "CURRENT_TRUST_POLICY_VERSION",
    "NEW_TRUST_POLICY_VERSION",
    "C31_CALIBRATION_ROOT",
    "C42_CALIBRATION_ROOT",
    "TRUSTED_CALIBRATION_ROOTS",
    "TRUST_POLICY_REGISTRY",
    "get_trust_policy",
    "lookup_trust_policy",
]
