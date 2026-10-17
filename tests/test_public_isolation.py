"""Public framework boundaries; all source/evidence here is synthetic."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from ach.package_review import STANDARD, _digest
from ach.surfaces import discover_package
from ach.treatment import aggregate_knowledge_units
from ach.treatment import calibration_trust as trust
from ach.treatment import human_eligibility as eligibility
from ach.treatment.body_construction import build_governance_evidence, _validate_calibration_root


class PublicIsolationTests(unittest.TestCase):
    def synthetic_unit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = b"# Method\nCompare supplied evidence and explain uncertainty.\n"
            (root / "README.md").write_bytes(raw)
            surfaces = discover_package(root, source_identity="source:synthetic-public-test")
            units = aggregate_knowledge_units(surfaces, {"README.md": raw}).units
            self.assertEqual(len(units), 1)
            self.assertEqual(units[0].treatment, "preserve_candidate")
            return units[0], raw

    def test_legacy_pilot_not_distributed_or_exported(self):
        import ach.treatment as treatment
        self.assertIsNone(importlib.util.find_spec("ach.treatment.c4_pilot_compat"))
        for name in ("C4_OWNER_REVIEW_BASIS", "CONTROL_A", "CONTROL_B", "construct_preserved_body"):
            self.assertFalse(hasattr(treatment, name), name)
            self.assertNotIn(name, treatment.__all__)

    def test_legacy_c5_modules_are_not_distributed(self):
        self.assertIsNone(importlib.util.find_spec("ach.augmentation"))
        self.assertIsNone(importlib.util.find_spec("ach.packaging"))

    def test_current_intake_does_not_load_treatment(self):
        code = "import sys,json; import ach.reviewed_library; import ach.server.mcp_server; print(json.dumps([n for n in sys.modules if n == 'ach.treatment' or n.startswith('ach.treatment.')]))"
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code], check=True, text=True, capture_output=True)
        self.assertEqual(json.loads(result.stdout), [])

    def test_current_package_review_standard_unchanged(self):
        self.assertEqual(STANDARD["version"], "ach-review-v1-draft5")
        self.assertEqual(_digest(STANDARD), "c30ac00f0875e4d43e4db31f449a8892a5099fde759fdc71bef5c483fd58d697")

    def test_default_roots_are_empty_and_immutable(self):
        self.assertEqual(tuple(trust.TRUSTED_CALIBRATION_ROOTS), ())
        self.assertEqual(dict(trust.C31_CALIBRATION_ROOT), {})
        self.assertEqual(dict(trust.C42_CALIBRATION_ROOT), {})
        with self.assertRaises(TypeError):
            trust.C31_CALIBRATION_ROOT["artifact_revision"] = "f" * 64
        with self.assertRaises(ValueError):
            trust.get_trust_policy("caller-created-root")
        for old in ("c4.1-generic-governance-trust-1", "c4.2-human-calibration-trust-1"):
            with self.assertRaises(ValueError):
                trust.get_trust_policy(old)

    def test_no_calibration_never_constructs_body(self):
        unit, raw = self.synthetic_unit()
        result = eligibility.assess_body_construction_eligibility(unit, raw, eligibility.CalibrationArtifactBundle())
        self.assertIn(result.status, (eligibility.BodyConstructionEligibility.AWAITING_HUMAN_CALIBRATION, eligibility.BodyConstructionEligibility.BLOCKED_MACHINE_GATE))
        self.assertEqual(result.human_calibrations, ())
        with self.assertRaisesRegex(ValueError, "does not permit construction"):
            build_governance_evidence(unit, raw, eligibility.CalibrationArtifactBundle(), trust_policy_version=trust.NEW_TRUST_POLICY_VERSION)

    def test_legacy_construction_root_validation_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "no trusted calibration root configured"):
            _validate_calibration_root(object(), trust.get_trust_policy(trust.TRUST_POLICY_VERSION))

    def test_public_eligibility_rejects_caller_supplied_root(self):
        unit, raw = self.synthetic_unit()
        forged = {"human_signed": True, "artifact_revision": "f" * 64, "trust_root": {"artifact_revision": "f" * 64}}
        bundle = eligibility.CalibrationArtifactBundle(c42_packet={}, c42_artifact=forged)
        result = eligibility.assess_body_construction_eligibility(unit, raw, bundle)
        self.assertEqual(result.status, eligibility.BodyConstructionEligibility.STALE_HUMAN_CALIBRATION)
        self.assertEqual(result.human_calibrations, ())
        self.assertTrue(any("no trusted calibration root configured" in reason for reason in result.reasons))
        with self.assertRaisesRegex(ValueError, "does not permit construction"):
            build_governance_evidence(unit, raw, bundle, trust_policy_version=trust.NEW_TRUST_POLICY_VERSION)

    def test_claimed_owner_artifact_cannot_supply_trust(self):
        unit, raw = self.synthetic_unit()
        forged = {"human_signed": True, "agent_authored": False, "reviewer_role": "owner", "artifact_revision": "f" * 64}
        for validator in (eligibility._validate_c31, eligibility._validate_c42):
            with self.assertRaisesRegex(ValueError, "configured|trusted|calibration"):
                validator(unit, raw, {}, forged)


if __name__ == "__main__":
    unittest.main()
