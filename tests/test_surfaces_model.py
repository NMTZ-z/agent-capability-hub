from __future__ import annotations

import copy
import json
import re
import unittest
from dataclasses import replace

from ach.surfaces import (
    Assessment,
    Boundary,
    Evidence,
    HashIdentity,
    PayloadIdentity,
    Provenance,
    SourceLocation,
    Surface,
    SurfaceIdentity,
    TaggedValue,
    evidence_revision,
    is_evidence_current,
    surface_from_dict,
    surface_id,
    surface_map_from_json,
    surface_map_to_json,
    surface_to_dict,
)


def complete_hash(value: str = "a") -> HashIdentity:
    return HashIdentity(sha256=value * 64, state="complete")


def location(path: str = "docs/guide.md", *, line: int = 4, anchor: str = "intro") -> SourceLocation:
    return SourceLocation(relative_path=path, line=line, end_line=line, anchor=anchor)


def provenance(
    *,
    package: HashIdentity | None = None,
    body: HashIdentity | None = None,
    payload: PayloadIdentity | None = None,
    source_revision: TaggedValue[str] | None = None,
    extractor_version: str = "c1-surface-1",
    policy_version: str = "c1-boundary-1",
) -> Provenance:
    return Provenance(
        package=package or complete_hash("a"),
        body=body or complete_hash("b"),
        payload=payload or PayloadIdentity(
            presence="absent",
            hash=HashIdentity(sha256=None, state="unknown", reason="no payload"),
            relative_paths=(),
        ),
        source_revision=source_revision or TaggedValue(
            state="unknown", value=None, reason="source revision unavailable"
        ),
        extractor_version=extractor_version,
        policy_version=policy_version,
    )


def make_surface(
    *,
    prov: Provenance | None = None,
    descriptor: dict[str, object] | None = None,
    payload: dict[str, object] | None = None,
    evidence_state: str = "discovered",
    certainty: str = "certain",
) -> Surface:
    identity = SurfaceIdentity(
        surface_id=surface_id(
            source_identity="source:demo",
            source_path="docs/guide.md",
            surface_kind="knowledge",
            capability_key="section:intro@4",
        ),
        source_identity="source:demo",
        surface_kind="knowledge",
        capability_type="expert",
        source_path="docs/guide.md",
        source_location=location(),
        capability_key="section:intro@4",
    )
    evidence = Evidence(
        evidence_type="document_section",
        evidence_location=location(),
        descriptor=descriptor or {"semantic_role": "methodology", "signals": ["plan"]},
        state=evidence_state,
        certainty=certainty,
        evidence_revision="0" * 64,
    )
    surface = Surface(
        identity=identity,
        provenance=prov or provenance(),
        evidence=(evidence,),
        boundary=Boundary(
            runtime_verification_required=True,
            safety_assessment=Assessment("not_assessed", "C1 does not assess safety"),
            admission_assessment=Assessment("not_assessed", "admission is separate"),
            compatibility_assessment=Assessment("not_assessed", "host compatibility is separate"),
        ),
        errors=(),
        payload=payload or {"content_location": "docs/guide.md", "semantic_role": "methodology"},
    )
    return replace(surface, evidence=tuple(replace(item, evidence_revision=evidence_revision(surface)) for item in surface.evidence))


class SurfaceModelTests(unittest.TestCase):
    def test_surface_id_is_stable_and_has_versioned_sha256(self) -> None:
        kwargs = {
            "source_identity": "source:demo",
            "source_path": "pkg/tool.py",
            "surface_kind": "runtime",
            "capability_key": "function:pkg.tool.run@12",
        }
        first = surface_id(**kwargs)
        self.assertEqual(first, surface_id(**kwargs))
        self.assertRegex(first, r"^surface:v1:[0-9a-f]{64}$")
        self.assertNotEqual(first, surface_id(**{**kwargs, "capability_key": "function:pkg.tool.run@20"}))

    def test_source_location_and_identity_retain_anchor_for_same_name(self) -> None:
        one = location("pkg/tool.py", line=10, anchor="function:run#1")
        two = location("pkg/tool.py", line=30, anchor="function:run#2")
        self.assertNotEqual(
            surface_id(
                source_identity="source:demo",
                source_path=one.relative_path,
                surface_kind="runtime",
                capability_key=one.anchor or "",
            ),
            surface_id(
                source_identity="source:demo",
                source_path=two.relative_path,
                surface_kind="runtime",
                capability_key=two.anchor or "",
            ),
        )

    def test_provenance_derives_incomplete_state_and_allows_document_without_payload(self) -> None:
        self.assertEqual(provenance().completeness, "complete")
        self.assertEqual(
            provenance(body=HashIdentity(sha256=None, state="unknown", reason="not read")).completeness,
            "partial",
        )
        self.assertEqual(
            provenance(package=HashIdentity(sha256="c" * 64, state="partial", reason="limited")).completeness,
            "partial",
        )

    def test_invalid_hash_and_tagged_values_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            HashIdentity(sha256=None, state="complete")
        with self.assertRaises(ValueError):
            HashIdentity(sha256="not-a-sha", state="complete")
        with self.assertRaises(ValueError):
            HashIdentity(sha256="abc", state="partial", reason="truncated")
        with self.assertRaises(ValueError):
            TaggedValue(state="known", value=None, reason="missing")
        with self.assertRaises(ValueError):
            SourceLocation(relative_path="/absolute/file.py")
        with self.assertRaises(ValueError):
            SourceLocation(relative_path="../escape.py")

    def test_nested_descriptor_and_payload_are_deeply_immutable(self) -> None:
        surface = make_surface(
            descriptor={"nested": {"values": ["one"]}},
            payload={"nested": {"values": ["one"]}},
        )
        with self.assertRaises((TypeError, AttributeError)):
            surface.evidence[0].descriptor["nested"]["values"] += ("two",)  # type: ignore[index]
        with self.assertRaises((TypeError, AttributeError)):
            surface.payload["nested"]["values"] += ("two",)  # type: ignore[index]
        self.assertEqual(evidence_revision(surface), evidence_revision(surface))

    def test_evidence_revision_excludes_stored_revision_but_changes_with_inputs(self) -> None:
        surface = make_surface()
        revision = evidence_revision(surface)
        self.assertRegex(revision, r"^[0-9a-f]{64}$")
        stored = copy.deepcopy(surface_to_dict(surface))
        stored["evidence"][0]["evidence_revision"] = "f" * 64  # type: ignore[index]
        tampered = replace(surface, evidence=(replace(surface.evidence[0], evidence_revision="f" * 64),))
        self.assertEqual(revision, evidence_revision(tampered))
        with self.assertRaises(ValueError):
            surface_from_dict(stored)
        changed = make_surface(descriptor={"semantic_role": "review"})
        self.assertNotEqual(revision, evidence_revision(changed))

    def test_evidence_current_requires_matching_provenance_inputs_and_versions(self) -> None:
        surface = make_surface()
        current = {"package": surface.provenance.package, "body": surface.provenance.body}
        self.assertTrue(is_evidence_current(surface, current_provenance=surface.provenance, current_input_hashes=current))
        self.assertFalse(
            is_evidence_current(
                surface,
                current_provenance=provenance(extractor_version="c1-surface-2"),
                current_input_hashes=current,
            )
        )
        self.assertFalse(
            is_evidence_current(
                surface,
                current_provenance=surface.provenance,
                current_input_hashes={"package": complete_hash("c"), "body": surface.provenance.body},
            )
        )
        self.assertFalse(is_evidence_current(surface, current_provenance=surface.provenance, current_input_hashes={}))

    def test_evidence_current_fails_closed_for_matching_incomplete_provenance(self) -> None:
        partial = provenance(body=HashIdentity(sha256=None, state="unknown", reason="not read"))
        surface = make_surface(prov=partial)
        self.assertFalse(
            is_evidence_current(
                surface,
                current_provenance=partial,
                current_input_hashes={"package": partial.package, "body": partial.body},
            )
        )

    def test_payload_presence_unknown_cannot_carry_complete_hash(self) -> None:
        with self.assertRaises(ValueError):
            PayloadIdentity(presence="unknown", hash=complete_hash("z"))

    def test_evidence_current_invalidates_source_revision_and_present_payload(self) -> None:
        present_payload = PayloadIdentity(
            presence="present",
            hash=complete_hash("d"),
            relative_paths=("payload/tool.py",),
        )
        source_revision = TaggedValue(state="known", value="git:one")
        surface = make_surface(
            prov=provenance(payload=present_payload, source_revision=source_revision),
        )
        current = {
            "package": surface.provenance.package,
            "body": surface.provenance.body,
            "payload": present_payload.hash,
        }
        self.assertTrue(is_evidence_current(surface, current_provenance=surface.provenance, current_input_hashes=current))
        changed_revision = provenance(payload=present_payload, source_revision=TaggedValue(state="known", value="git:two"))
        self.assertFalse(is_evidence_current(surface, current_provenance=changed_revision, current_input_hashes=current))
        changed_payload = provenance(payload=PayloadIdentity(
            presence="present", hash=complete_hash("e"), relative_paths=("payload/tool.py",)
        ), source_revision=source_revision)
        self.assertFalse(is_evidence_current(surface, current_provenance=changed_payload, current_input_hashes=current))

    def test_invalid_boundary_and_evidence_state_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            Boundary(
                runtime_verification_required=False,
                safety_assessment=Assessment("not_assessed", "x"),
                admission_assessment=Assessment("not_assessed", "x"),
                compatibility_assessment=Assessment("not_assessed", "x"),
            )
        with self.assertRaises(ValueError):
            Evidence(
                evidence_type="x",
                evidence_location=location(),
                descriptor={},
                state="unknown",
                certainty="certain",
                evidence_revision="0" * 64,
            )
        with self.assertRaises(ValueError):
            Evidence(
                evidence_type="x",
                evidence_location=location(),
                descriptor={},
                state="error",
                certainty="probable",
                evidence_revision="0" * 64,
            )
        with self.assertRaises(ValueError):
            Evidence(
                evidence_type="x",
                evidence_location=location(),
                descriptor={},
                state="error",
                certainty="certain",
                evidence_revision="0" * 64,
            )

    def test_payload_rejects_unverified_conclusion_fields(self) -> None:
        for field in ("callable_safe", "executable", "installed", "healthy", "permitted"):
            with self.assertRaises(ValueError):
                make_surface(payload={field: True})

    def test_surface_map_rejects_duplicate_ids(self) -> None:
        from ach.surfaces import SurfaceMap

        surface = make_surface()
        with self.assertRaises(ValueError):
            SurfaceMap(
                source_identity="source:demo",
                package_root=".",
                surfaces=(surface, surface),
                errors=(),
                report_revision="0" * 64,
            )

    def test_json_roundtrip_is_canonical_and_preserves_unknown_state(self) -> None:
        surface = make_surface(
            prov=provenance(source_revision=TaggedValue(state="unknown", value=None, reason="unavailable")),
        )
        first = surface_to_dict(surface)
        encoded = json.dumps(first, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        decoded = surface_from_dict(json.loads(encoded))
        self.assertEqual(surface_to_dict(decoded), first)
        self.assertEqual(encoded, json.dumps(surface_to_dict(decoded), ensure_ascii=False, sort_keys=True, separators=(",", ":")))

    def test_json_tampering_and_invalid_state_are_rejected(self) -> None:
        data = surface_to_dict(make_surface())
        tampered_id = copy.deepcopy(data)
        tampered_id["identity"]["surface_id"] = "surface:v1:" + "0" * 64  # type: ignore[index]
        with self.assertRaises(ValueError):
            surface_from_dict(tampered_id)
        tampered_revision = copy.deepcopy(data)
        tampered_revision["evidence"][0]["evidence_revision"] = "1" * 64  # type: ignore[index]
        with self.assertRaises(ValueError):
            surface_from_dict(tampered_revision)
        invalid = copy.deepcopy(data)
        invalid["boundary"]["runtime_verification_required"] = False  # type: ignore[index]
        with self.assertRaises(ValueError):
            surface_from_dict(invalid)

    def test_surface_map_json_roundtrip_is_deterministic(self) -> None:
        surface = make_surface()
        from ach.surfaces import SurfaceMap

        report = SurfaceMap(
            source_identity="source:demo",
            package_root="pkg",
            surfaces=(surface,),
            errors=(),
            report_revision="2" * 64,
        )
        encoded = surface_map_to_json(report)
        self.assertTrue(encoded.endswith("\n"))
        self.assertEqual(encoded, surface_map_to_json(surface_map_from_json(encoded)))


if __name__ == "__main__":
    unittest.main()
