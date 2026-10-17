"""Small, immutable public data model for C1 capability surfaces."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import PurePosixPath
from types import MappingProxyType
from typing import Any, Generic, Literal, Mapping, TypeVar


SurfaceKind = Literal["knowledge", "runtime", "data", "security"]
ErrorCode = Literal["unknown", "parse_error", "boundary_error", "unsupported"]
_SURFACE_KINDS = frozenset({"knowledge", "runtime", "data", "security"})
_ERROR_CODES = frozenset({"unknown", "parse_error", "boundary_error", "unsupported"})
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
_PATH_DRIVE = re.compile(r"^[A-Za-z]:")
_FORBIDDEN_PAYLOAD_KEYS = frozenset(
    {
        "safe", "enabled", "callable", "compatible", "risk_tier", "treatment",
        "callable_safe", "executable", "installed", "healthy", "permitted",
    }
)
T = TypeVar("T")


def _nonempty(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field_name} must be a non-empty string")
    return value


def _validate_relative_path(value: Any, field_name: str, *, allow_dot: bool = False) -> str:
    value = _nonempty(value, field_name)
    if value.startswith(("/", "\\")) or _PATH_DRIVE.match(value):
        raise ValueError(f"{field_name} must be relative")
    normalized = value.replace("\\", "/")
    raw_parts = normalized.split("/")
    if any(part == "." for part in raw_parts) and not (allow_dot and normalized == "."):
        raise ValueError(f"{field_name} must not contain dot path components")
    parts = PurePosixPath(normalized).parts
    if ".." in parts or ("." in parts and not (allow_dot and normalized == ".")):
        raise ValueError(f"{field_name} must not contain dot path components")
    if normalized != value or normalized == "" or PurePosixPath(normalized).as_posix() != normalized:
        raise ValueError(f"{field_name} must use normalized POSIX separators")
    return normalized


def _freeze(value: Any) -> Any:
    if isinstance(value, Mapping):
        if not all(isinstance(key, str) for key in value):
            raise ValueError("mapping keys must be strings")
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    if value is None or isinstance(value, (str, int, float, bool)):
        if isinstance(value, float) and (value != value or value in (float("inf"), float("-inf"))):
            raise ValueError("non-finite floats are not supported")
        return value
    raise ValueError(f"unsupported nested value: {type(value).__name__}")


def _thaw(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


def _canonical_bytes(value: Any) -> bytes:
    return (
        json.dumps(_thaw(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        .encode("utf-8")
    )


def _hash_hex(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


@dataclass(frozen=True)
class TaggedValue(Generic[T]):
    state: Literal["known", "unknown"]
    value: T | None
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.state not in {"known", "unknown"}:
            raise ValueError("tagged value state must be known or unknown")
        if self.state == "known" and self.value is None:
            raise ValueError("known tagged value requires a value")
        if self.state == "unknown" and self.value is not None:
            raise ValueError("unknown tagged value cannot carry a value")
        if self.reason is not None and (not isinstance(self.reason, str) or not self.reason.strip()):
            raise ValueError("tagged value reason must be non-empty when supplied")


@dataclass(frozen=True)
class SourceLocation:
    relative_path: str
    line: int | None = None
    column: int | None = None
    anchor: str | None = None
    end_line: int | None = None
    end_column: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.relative_path, str):
            raise ValueError("relative_path must be a string")
        object.__setattr__(self, "relative_path", _validate_relative_path(self.relative_path, "relative_path"))
        for name in ("line", "end_line"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 1):
                raise ValueError(f"{name} must be a positive integer when supplied")
        for name in ("column", "end_column"):
            value = getattr(self, name)
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
                raise ValueError(f"{name} must be a non-negative integer when supplied")
        if self.line is None and self.end_line is not None:
            raise ValueError("end_line requires line")
        if self.column is None and self.end_column is not None:
            raise ValueError("end_column requires column")
        if self.line is not None and self.end_line is not None and self.end_line < self.line:
            raise ValueError("end_line cannot precede line")
        if (
            self.line is not None
            and self.end_line == self.line
            and self.column is not None
            and self.end_column is not None
            and self.end_column < self.column
        ):
            raise ValueError("end_column cannot precede column on the same line")
        if self.anchor is not None and (not isinstance(self.anchor, str) or not self.anchor.strip()):
            raise ValueError("anchor must be non-empty when supplied")

    @property
    def start_line(self) -> int | None:
        return self.line

    @property
    def start_column(self) -> int | None:
        return self.column


@dataclass(frozen=True)
class SurfaceIdentity:
    surface_id: str
    source_identity: str
    surface_kind: SurfaceKind
    capability_type: str
    source_path: str
    source_location: SourceLocation
    capability_key: str

    def __post_init__(self) -> None:
        if not isinstance(self.source_location, SourceLocation):
            raise ValueError("source_location must be a SourceLocation")
        if not isinstance(self.surface_id, str) or not self.surface_id.startswith("surface:v1:"):
            raise ValueError("surface_id must use the surface:v1 prefix")
        if not _HEX64.fullmatch(self.surface_id.removeprefix("surface:v1:")):
            raise ValueError("surface_id must contain a lowercase SHA-256")
        _nonempty(self.source_identity, "source_identity")
        if self.surface_kind not in _SURFACE_KINDS:
            raise ValueError("unsupported surface_kind")
        _nonempty(self.capability_type, "capability_type")
        object.__setattr__(self, "source_path", _validate_relative_path(self.source_path, "source_path"))
        if self.source_location.relative_path != self.source_path:
            raise ValueError("source_path must match source_location.relative_path")
        _nonempty(self.capability_key, "capability_key")


@dataclass(frozen=True)
class HashIdentity:
    sha256: str | None
    state: Literal["complete", "partial", "unknown"]
    reason: str | None = None

    def __post_init__(self) -> None:
        if self.state not in {"complete", "partial", "unknown"}:
            raise ValueError("hash state must be complete, partial, or unknown")
        if self.state == "complete":
            if not isinstance(self.sha256, str) or not _HEX64.fullmatch(self.sha256):
                raise ValueError("complete hash requires a lowercase SHA-256")
        elif self.state == "unknown":
            if self.sha256 is not None:
                raise ValueError("unknown hash cannot carry a digest")
        elif self.sha256 is not None:
            if not isinstance(self.sha256, str) or not _HEX64.fullmatch(self.sha256):
                raise ValueError("partial hash must be a full lowercase SHA-256")
        if self.reason is not None and (not isinstance(self.reason, str) or not self.reason.strip()):
            raise ValueError("hash reason must be non-empty when supplied")


@dataclass(frozen=True)
class PayloadIdentity:
    presence: Literal["absent", "present", "unknown"]
    hash: HashIdentity
    relative_paths: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.hash, HashIdentity):
            raise ValueError("payload hash must be a HashIdentity")
        if not isinstance(self.relative_paths, (tuple, list)):
            raise ValueError("payload relative_paths must be a sequence")
        if self.presence not in {"absent", "present", "unknown"}:
            raise ValueError("payload presence must be absent, present, or unknown")
        paths = tuple(_validate_relative_path(path, "payload relative path") for path in self.relative_paths)
        if tuple(sorted(set(paths))) != paths:
            raise ValueError("payload relative paths must be sorted and unique")
        object.__setattr__(self, "relative_paths", paths)
        if self.presence == "absent" and (paths or self.hash.state != "unknown"):
            raise ValueError("absent payload must have no paths and an unknown hash")
        if self.presence == "unknown" and paths:
            raise ValueError("unknown payload cannot carry selected paths")
        if self.presence == "unknown" and self.hash.state != "unknown":
            raise ValueError("unknown payload must have an unknown hash")
        if self.presence == "present" and self.hash.state == "unknown" and not self.hash.reason:
            raise ValueError("present payload with unknown hash needs a reason")


@dataclass(frozen=True)
class Provenance:
    package: HashIdentity
    body: HashIdentity
    payload: PayloadIdentity
    source_revision: TaggedValue[str]
    extractor_version: str
    policy_version: str
    completeness: Literal["complete", "partial", "unknown"] = "unknown"

    def __post_init__(self) -> None:
        if not isinstance(self.package, HashIdentity) or not isinstance(self.body, HashIdentity):
            raise ValueError("package and body must be HashIdentity values")
        if not isinstance(self.payload, PayloadIdentity) or not isinstance(self.source_revision, TaggedValue):
            raise ValueError("payload and source_revision have invalid types")
        if self.source_revision.state == "known" and not isinstance(self.source_revision.value, str):
            raise ValueError("known source_revision must be a string")
        _nonempty(self.extractor_version, "extractor_version")
        _nonempty(self.policy_version, "policy_version")
        states = [self.package.state, self.body.state]
        payload_complete = self.payload.presence == "absent" or self.payload.hash.state == "complete"
        payload_partial = self.payload.presence == "present" and self.payload.hash.state == "partial"
        states.append("complete" if payload_complete else "partial" if payload_partial else "unknown")
        if all(state == "complete" for state in states):
            completeness = "complete"
        elif any(state in {"complete", "partial"} for state in states):
            completeness = "partial"
        else:
            completeness = "unknown"
        object.__setattr__(self, "completeness", completeness)


@dataclass(frozen=True)
class Evidence:
    evidence_type: str
    evidence_location: SourceLocation
    descriptor: Mapping[str, object]
    state: Literal["discovered", "declared", "unknown", "error"]
    certainty: Literal["certain", "probable", "unknown"]
    evidence_revision: str

    def __post_init__(self) -> None:
        if not isinstance(self.evidence_location, SourceLocation):
            raise ValueError("evidence_location must be a SourceLocation")
        _nonempty(self.evidence_type, "evidence_type")
        if self.state not in {"discovered", "declared", "unknown", "error"}:
            raise ValueError("unsupported evidence state")
        if self.certainty not in {"certain", "probable", "unknown"}:
            raise ValueError("unsupported evidence certainty")
        if self.state == "error" and self.certainty != "unknown":
            raise ValueError("error evidence must have unknown certainty")
        if self.state == "unknown" and self.certainty == "certain":
            raise ValueError("unknown evidence cannot be certain")
        if not isinstance(self.evidence_revision, str) or not _HEX64.fullmatch(self.evidence_revision):
            raise ValueError("evidence_revision must be a lowercase SHA-256")
        frozen = _freeze(self.descriptor)
        if not isinstance(frozen, Mapping):
            raise ValueError("descriptor must be a mapping")
        object.__setattr__(self, "descriptor", frozen)


@dataclass(frozen=True)
class Assessment:
    state: Literal["not_assessed", "unknown"]
    reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str):
            raise ValueError("assessment reason must be a string")
        if self.state not in {"not_assessed", "unknown"}:
            raise ValueError("assessment state must be not_assessed or unknown")
        _nonempty(self.reason, "assessment reason")


@dataclass(frozen=True)
class Boundary:
    runtime_verification_required: bool
    safety_assessment: Assessment
    admission_assessment: Assessment
    compatibility_assessment: Assessment

    def __post_init__(self) -> None:
        if self.runtime_verification_required is not True:
            raise ValueError("C1 requires runtime_verification_required=True")
        for name in ("safety_assessment", "admission_assessment", "compatibility_assessment"):
            if not isinstance(getattr(self, name), Assessment):
                raise ValueError(f"{name} must be an Assessment")


@dataclass(frozen=True)
class SurfaceError:
    code: ErrorCode
    source_location: SourceLocation
    reason: str

    def __post_init__(self) -> None:
        if not isinstance(self.source_location, SourceLocation):
            raise ValueError("source_location must be a SourceLocation")
        if self.code not in _ERROR_CODES:
            raise ValueError("unsupported surface error code")
        _nonempty(self.reason, "surface error reason")


@dataclass(frozen=True)
class Surface:
    identity: SurfaceIdentity
    provenance: Provenance
    evidence: tuple[Evidence, ...]
    boundary: Boundary
    errors: tuple[SurfaceError, ...]
    payload: Mapping[str, object]

    def __post_init__(self) -> None:
        if not isinstance(self.identity, SurfaceIdentity):
            raise ValueError("identity must be a SurfaceIdentity")
        if not isinstance(self.provenance, Provenance):
            raise ValueError("provenance must be a Provenance")
        if not isinstance(self.boundary, Boundary):
            raise ValueError("boundary must be a Boundary")
        evidence = tuple(self.evidence)
        errors = tuple(self.errors)
        if not evidence:
            raise ValueError("surface requires at least one evidence item")
        if not all(isinstance(item, Evidence) for item in evidence):
            raise ValueError("evidence must contain Evidence items")
        if not all(isinstance(item, SurfaceError) for item in errors):
            raise ValueError("errors must contain SurfaceError items")
        frozen_payload = _freeze(self.payload)
        if not isinstance(frozen_payload, Mapping):
            raise ValueError("payload must be a mapping")
        def forbidden_keys(value: Any) -> set[str]:
            if isinstance(value, Mapping):
                found = set(_FORBIDDEN_PAYLOAD_KEYS & set(value))
                for nested in value.values():
                    found.update(forbidden_keys(nested))
                return found
            if isinstance(value, tuple):
                found: set[str] = set()
                for nested in value:
                    found.update(forbidden_keys(nested))
                return found
            return set()

        forbidden = forbidden_keys(frozen_payload)
        if forbidden:
            raise ValueError(f"payload carries prohibited conclusion fields: {sorted(forbidden)}")
        object.__setattr__(self, "evidence", evidence)
        object.__setattr__(self, "errors", errors)
        object.__setattr__(self, "payload", frozen_payload)


@dataclass(frozen=True)
class SurfaceMap:
    source_identity: str
    package_root: str
    surfaces: tuple[Surface, ...]
    errors: tuple[SurfaceError, ...]
    report_revision: str

    def __post_init__(self) -> None:
        if not isinstance(self.surfaces, (tuple, list)) or not isinstance(self.errors, (tuple, list)):
            raise ValueError("surfaces and errors must be sequences")
        _nonempty(self.source_identity, "source_identity")
        object.__setattr__(self, "package_root", _validate_relative_path(self.package_root, "package_root", allow_dot=True))
        surfaces = tuple(self.surfaces)
        errors = tuple(self.errors)
        if not all(isinstance(item, Surface) for item in surfaces):
            raise ValueError("surfaces must contain Surface items")
        if any(item.identity.source_identity != self.source_identity for item in surfaces):
            raise ValueError("surface source identities must match the map source identity")
        identities = [item.identity.surface_id for item in surfaces]
        if len(identities) != len(set(identities)):
            raise ValueError("surface map cannot contain duplicate surface_id values")
        if not all(isinstance(item, SurfaceError) for item in errors):
            raise ValueError("errors must contain SurfaceError items")
        object.__setattr__(self, "surfaces", surfaces)
        object.__setattr__(self, "errors", errors)
        if not isinstance(self.report_revision, str) or not _HEX64.fullmatch(self.report_revision):
            raise ValueError("report_revision must be a lowercase SHA-256")
        # Like Provenance.completeness, report_revision is derived from the
        # complete map and cannot be caller-forged at construction time.
        object.__setattr__(self, "report_revision", _report_revision(self))


@dataclass(frozen=True)
class DiscoveryResult:
    surfaces: tuple[Surface, ...]
    errors: tuple[SurfaceError, ...]

    def __post_init__(self) -> None:
        if not all(isinstance(item, Surface) for item in self.surfaces):
            raise ValueError("surfaces must contain Surface items")
        if not all(isinstance(item, SurfaceError) for item in self.errors):
            raise ValueError("errors must contain SurfaceError items")


def surface_id(*, source_identity: str, source_path: str, surface_kind: SurfaceKind, capability_key: str) -> str:
    """Return a stable identity that excludes content hashes."""

    _nonempty(source_identity, "source_identity")
    source_path = _validate_relative_path(source_path, "source_path")
    if surface_kind not in _SURFACE_KINDS:
        raise ValueError("unsupported surface_kind")
    capability_key = _nonempty(capability_key, "capability_key")
    identity = {
        "capability_key": capability_key,
        "source_identity": source_identity,
        "source_path": source_path,
        "surface_kind": surface_kind,
    }
    return "surface:v1:" + _hash_hex(identity)


def _location_to_dict(location: SourceLocation) -> dict[str, object]:
    return {
        "anchor": location.anchor,
        "column": location.column,
        "end_column": location.end_column,
        "end_line": location.end_line,
        "line": location.line,
        "relative_path": location.relative_path,
    }


def _location_from_dict(data: Mapping[str, object]) -> SourceLocation:
    if not isinstance(data, Mapping):
        raise ValueError("location must be a mapping")
    if "relative_path" not in data:
        raise ValueError("location missing relative_path")
    return SourceLocation(
        relative_path=data["relative_path"],
        line=data.get("line", data.get("start_line")),
        column=data.get("column", data.get("start_column")),
        end_line=data.get("end_line"),
        end_column=data.get("end_column"),
        anchor=data.get("anchor"),
    )


def _hash_to_dict(value: HashIdentity) -> dict[str, object]:
    return {"reason": value.reason, "sha256": value.sha256, "state": value.state}


def _hash_from_dict(data: Mapping[str, object]) -> HashIdentity:
    if not isinstance(data, Mapping) or "state" not in data:
        raise ValueError("hash must contain state")
    return HashIdentity(sha256=data.get("sha256"), state=data["state"], reason=data.get("reason"))


def _tagged_to_dict(value: TaggedValue[Any]) -> dict[str, object]:
    return {"reason": value.reason, "state": value.state, "value": value.value}


def _tagged_from_dict(data: Mapping[str, object]) -> TaggedValue[Any]:
    if not isinstance(data, Mapping) or "state" not in data:
        raise ValueError("tagged value must contain state")
    return TaggedValue(state=data["state"], value=data.get("value"), reason=data.get("reason"))


def surface_to_dict(surface: Surface) -> dict[str, object]:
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
            "runtime_verification_required": True,
            "safety_assessment": {
                "reason": surface.boundary.safety_assessment.reason,
                "state": surface.boundary.safety_assessment.state,
            },
        },
        "errors": [
            {"code": item.code, "reason": item.reason, "source_location": _location_to_dict(item.source_location)}
            for item in surface.errors
        ],
        "evidence": [
            {
                "certainty": item.certainty,
                "descriptor": _thaw(item.descriptor),
                "evidence_location": _location_to_dict(item.evidence_location),
                "evidence_revision": item.evidence_revision,
                "evidence_type": item.evidence_type,
                "state": item.state,
            }
            for item in surface.evidence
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
            "source_revision": _tagged_to_dict(surface.provenance.source_revision),
        },
    }


def _assessment_from_dict(data: Mapping[str, object]) -> Assessment:
    if not isinstance(data, Mapping) or "state" not in data or "reason" not in data:
        raise ValueError("assessment is missing required fields")
    return Assessment(state=data["state"], reason=data["reason"])


def surface_from_dict(data: Mapping[str, object]) -> Surface:
    """Parse and validate a Surface, including its stored evidence revisions."""

    if not isinstance(data, Mapping):
        raise ValueError("surface data must be a mapping")
    required = {"boundary", "errors", "evidence", "identity", "payload", "provenance"}
    missing = sorted(required - set(data))
    if missing:
        raise ValueError(f"surface data missing required fields: {', '.join(missing)}")
    if not isinstance(data["errors"], list) or not isinstance(data["evidence"], list):
        raise ValueError("surface errors and evidence must be arrays")
    identity_data = data["identity"]
    identity = SurfaceIdentity(
        surface_id=identity_data["surface_id"],
        source_identity=identity_data["source_identity"],
        surface_kind=identity_data["surface_kind"],
        capability_type=identity_data["capability_type"],
        source_path=identity_data["source_path"],
        source_location=_location_from_dict(identity_data["source_location"]),
        capability_key=identity_data["capability_key"],
    )
    expected_id = surface_id(
        source_identity=identity.source_identity,
        source_path=identity.source_path,
        surface_kind=identity.surface_kind,
        capability_key=identity.capability_key,
    )
    if identity.surface_id != expected_id:
        raise ValueError("surface_id does not match the identity fields")
    provenance_data = data["provenance"]
    parsed_provenance = Provenance(
        package=_hash_from_dict(provenance_data["package"]),
        body=_hash_from_dict(provenance_data["body"]),
        payload=PayloadIdentity(
            presence=provenance_data["payload"]["presence"],
            hash=_hash_from_dict(provenance_data["payload"]["hash"]),
            relative_paths=tuple(provenance_data["payload"].get("relative_paths", ())),
        ),
        source_revision=_tagged_from_dict(provenance_data["source_revision"]),
        extractor_version=provenance_data["extractor_version"],
        policy_version=provenance_data["policy_version"],
    )
    if provenance_data.get("completeness") != parsed_provenance.completeness:
        raise ValueError("provenance completeness is derived and cannot be forged")
    evidence = tuple(
        Evidence(
            evidence_type=item["evidence_type"],
            evidence_location=_location_from_dict(item["evidence_location"]),
            descriptor=item["descriptor"],
            state=item["state"],
            certainty=item["certainty"],
            evidence_revision=item["evidence_revision"],
        )
        for item in data["evidence"]
    )
    boundary_data = data["boundary"]
    boundary = Boundary(
        runtime_verification_required=boundary_data["runtime_verification_required"],
        safety_assessment=_assessment_from_dict(boundary_data["safety_assessment"]),
        admission_assessment=_assessment_from_dict(boundary_data["admission_assessment"]),
        compatibility_assessment=_assessment_from_dict(boundary_data["compatibility_assessment"]),
    )
    errors = tuple(
        SurfaceError(code=item["code"], source_location=_location_from_dict(item["source_location"]), reason=item["reason"])
        for item in data["errors"]
    )
    surface = Surface(
        identity=identity,
        provenance=parsed_provenance,
        evidence=evidence,
        boundary=boundary,
        errors=errors,
        payload=data["payload"],
    )
    from .provenance import evidence_revision

    expected_revision = evidence_revision(surface)
    if any(item.evidence_revision != expected_revision for item in evidence):
        raise ValueError("stored evidence_revision does not match the evidence inputs")
    return surface


def _surface_map_to_dict(surface_map: SurfaceMap) -> dict[str, object]:
    return {
        "errors": [
            {"code": item.code, "reason": item.reason, "source_location": _location_to_dict(item.source_location)}
            for item in surface_map.errors
        ],
        "package_root": surface_map.package_root,
        "report_revision": _report_revision(surface_map),
        "source_identity": surface_map.source_identity,
        "surfaces": [surface_to_dict(item) for item in surface_map.surfaces],
    }


def _report_revision_from_parts(source_identity: str, package_root: str, surfaces: tuple[Surface, ...], errors: tuple[SurfaceError, ...]) -> str:
    return _hash_hex({
        "errors": [
            {"code": item.code, "reason": item.reason, "source_location": _location_to_dict(item.source_location)}
            for item in errors
        ],
        "package_root": package_root,
        "source_identity": source_identity,
        "surfaces": [surface_to_dict(item) for item in surfaces],
    })


def _report_revision(surface_map: SurfaceMap) -> str:
    return _report_revision_from_parts(surface_map.source_identity, surface_map.package_root, surface_map.surfaces, surface_map.errors)


def surface_map_to_json(surface_map: SurfaceMap) -> str:
    if not isinstance(surface_map, SurfaceMap):
        raise TypeError("surface_map_to_json expects SurfaceMap")
    return json.dumps(_surface_map_to_dict(surface_map), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def surface_map_from_json(data: str) -> SurfaceMap:
    if not isinstance(data, str):
        raise TypeError("surface_map_from_json expects text")
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid surface map JSON: {exc}") from exc
    if not isinstance(parsed, Mapping):
        raise ValueError("surface map JSON must contain an object")
    required = {"errors", "package_root", "report_revision", "source_identity", "surfaces"}
    missing = sorted(required - set(parsed))
    if missing:
        raise ValueError(f"surface map JSON missing required fields: {', '.join(missing)}")
    if not isinstance(parsed["errors"], list) or not isinstance(parsed["surfaces"], list):
        raise ValueError("surface map errors and surfaces must be arrays")
    errors = tuple(
        SurfaceError(code=item["code"], source_location=_location_from_dict(item["source_location"]), reason=item["reason"])
        for item in parsed["errors"]
    )
    parsed_surfaces = tuple(surface_from_dict(item) for item in parsed["surfaces"])
    expected = _report_revision_from_parts(parsed["source_identity"], parsed["package_root"], parsed_surfaces, errors)
    if parsed["report_revision"] != expected:
        raise ValueError("report_revision does not match the complete surface map")
    result = SurfaceMap(
        source_identity=parsed["source_identity"],
        package_root=parsed["package_root"],
        surfaces=parsed_surfaces,
        errors=errors,
        report_revision=parsed["report_revision"],
    )
    return result
