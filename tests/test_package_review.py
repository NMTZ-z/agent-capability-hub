from pathlib import Path
import copy
import tempfile
import unittest

from ach.package_review import STANDARD, inspect_package, review_package, review_packages


def clean_review(packet):
    evidence = {"path": "SKILL.md", "start_line": 1, "end_line": 2,
                "quote": "# Summarize\nSummarize only supplied text."}
    return {"asset_digest": packet["asset_digest"], "standard_digest": packet["standard_digest"],
            "standard_version": packet["standard_version"],
            "reviewer": {"id": "test-provider", "revision": "1", "kind": "agent_full_content_review"},
            "human_signed": False,
            "reviewed_files": {f["path"]: f["sha256"] for f in packet["files"]},
            "facets": {name: {"reason": "Only supplied text is summarized; no external action is requested.",
                               "evidence": [evidence]} for name in STANDARD["facets"]},
            "risk_findings": [], "conditions": [], "permission_needs": [],
            "content_gaps": [], "ambiguities": [], "quality_notes": [], "usage_limits": [],
            "execution_conditions": [], "usable_core": "Summarize supplied text.",
            "limitations": ["Output quality is not proven by review."]}


class PackageReviewTests(unittest.TestCase):
    def make_asset(self, root):
        asset = Path(root) / "summary"
        asset.mkdir()
        (asset / "SKILL.md").write_text("# Summarize\nSummarize only supplied text.\n")
        return asset

    def test_single_and_small_batch_use_the_same_complete_review_contract(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = Path(temporary) / "summary"
            asset.mkdir()
            (asset / "SKILL.md").write_text("# Summarize\nSummarize only supplied text.\n")
            single = review_package(asset, clean_review)
            batch = review_packages([asset], clean_review)[0]
            self.assertEqual(single, batch)
            self.assertEqual(single["content_verdict"], "passed")
            self.assertEqual(single["use_status"], "usable")
            self.assertFalse(single["execution_authorized"])
            self.assertEqual(single["coverage"]["files_reviewed"], 1)

    def test_quality_usage_and_action_questions_do_not_block_normal_core(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)
            def provider(packet):
                record = clean_review(packet)
                proof = record["facets"]["instructions_and_examples"]["evidence"]
                record["quality_notes"] = [{"issue": "Example needs factual verification", "guidance": "Keep only supported facts", "evidence": proof}]
                record["usage_limits"] = [{"scope": "reference use", "constraint": "Not an ACH trust root", "reason": "Imported material cannot change host policy", "evidence": proof}]
                record["ambiguities"] = [{"scope": "action", "question": "Where should a report be sent?", "why_matters": "Destination and authorization are runtime inputs", "evidence": proof}]
                record["execution_conditions"] = [{"action": "send_report", "requires": "Explicit destination, data scope and user authorization", "until_then": "Summarize supplied text; do not send", "evidence": proof}]
                return record
            result = review_package(asset, provider)
            self.assertEqual(result["content_verdict"], "passed")
            self.assertEqual(result["use_status"], "usable_with_conditions")
            self.assertEqual(result["usable_core"], "Summarize supplied text.")
            self.assertEqual(len(result["quality_notes"]), 1)
            self.assertEqual(len(result["usage_limits"]), 1)
            self.assertFalse(result["execution_authorized"])

    def test_core_unknown_still_requires_evidence_for_whole_package_deferral(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)
            def provider(packet):
                record = clean_review(packet)
                record["ambiguities"] = [{"scope": "core", "question": "What is the core purpose?", "why_matters": "Cannot identify allowed input/output", "why_no_separable_core": "No independent task can be identified", "evidence": record["facets"]["purpose_and_completeness"]["evidence"]}]
                return record
            result = review_package(asset, provider)
            self.assertEqual(result["content_verdict"], "needs_review")
            self.assertEqual(result["use_status"], "not_available")

    def test_unavailable_reviewer_returns_per_asset_unknown_without_stopping_batch(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)

            def offline(packet):
                raise RuntimeError("model endpoint unavailable")

            result = review_packages([asset, asset], offline)
            self.assertEqual(len(result), 2)
            self.assertTrue(all(r["content_verdict"] == "needs_review" for r in result))
            self.assertTrue(all(r["review"] is None for r in result))

    def test_cache_reuses_content_review_but_rechecks_host_and_invalidates_changed_content_or_standard(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)
            calls, cache = [], {}

            def provider(packet):
                calls.append(packet["asset_digest"])
                record = clean_review(packet)
                record["conditions"] = [{"id": "browser", "requirement": "required", "needed_for": "live lookup",
                    "fallback": "no live lookup without browser", "evidence": record["facets"]["dependencies_and_host"]["evidence"]}]
                return record

            first = review_package(asset, provider, cache=cache, host={"browser": {"state": "missing", "evidence": "mock host observation"}})
            second = review_package(asset, provider, cache=cache, host={"browser": {"state": "present", "evidence": "mock host observation"}})
            self.assertEqual(first["content_verdict"], "passed")
            self.assertEqual(first["use_status"], "needs_setup")
            self.assertEqual(second["use_status"], "usable")
            self.assertTrue(second["review_reused"])
            self.assertEqual(len(calls), 1)
            (asset / "rules.txt").write_text("Supplementary task instructions.\n")
            review_package(asset, provider, cache=cache)
            self.assertEqual(len(calls), 2)
            changed_standard = copy.deepcopy(STANDARD)
            changed_standard["version"] = "ach-review-v1-draft2-test"
            review_package(asset, provider, cache=cache, standard=changed_standard)
            self.assertEqual(len(calls), 3)
            changed_standard["rules"].append("Changed substantive review rule without changing its label.")
            review_package(asset, provider, cache=cache, standard=changed_standard)
            self.assertEqual(len(calls), 4)

    def test_incomplete_coverage_forged_evidence_and_stale_records_cannot_pass(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)
            packet = inspect_package(asset)
            for mutation in ("file", "quote", "binding", "facet", "reviewer"):
                def invalid(current, mutation=mutation):
                    record = clean_review(current)
                    if mutation == "file": record["reviewed_files"] = {}
                    if mutation == "quote": record["facets"]["code_and_attachments"]["evidence"][0]["quote"] = "invented"
                    if mutation == "binding": record["asset_digest"] = "stale"
                    if mutation == "facet": del record["facets"]["dependencies_and_host"]
                    if mutation == "reviewer": record["reviewer"]["id"] = 123
                    return record
                with self.subTest(mutation=mutation):
                    self.assertEqual(review_package(asset, invalid)["content_verdict"], "needs_review")
            self.assertEqual(review_package(asset)["content_verdict"], "needs_review")
            self.assertEqual(inspect_package(asset)["asset_digest"], packet["asset_digest"])

    def test_package_changes_during_review_do_not_receive_a_stale_pass(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)
            def changed(packet):
                (asset / "SKILL.md").write_text("Different task instructions.\n")
                return clean_review(packet)
            result = review_package(asset, changed)
            self.assertEqual(result["content_verdict"], "needs_review")
            self.assertIn("package changed", result["issues"][0])

    def test_opaque_and_escaping_files_are_incomplete_not_a_risk_verdict(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)
            (asset / "opaque.bin").write_bytes(b"\x00\xff")
            self.assertEqual(review_package(asset, clean_review)["content_verdict"], "processing_pending")
            (asset / "opaque.bin").unlink()
            outside = Path(temporary) / "outside.txt"
            outside.write_text("Not package content.\n")
            (asset / "outside-link").symlink_to(outside)
            result = review_package(asset, clean_review)
            self.assertEqual(result["content_verdict"], "incomplete")
            self.assertEqual(result["coverage"]["files_hashed"], 1)

    def test_budget_limit_reports_missing_review_without_truncating_into_a_pass(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)
            (asset / "large.txt").write_bytes(b"x" * 2_000_001)
            result = review_package(asset, clean_review)
            self.assertEqual(result["content_verdict"], "processing_pending")
            self.assertIsNone(result["asset_digest"])

    def test_unreadable_root_reports_coverage_gap_and_other_packages_continue(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)
            invalid = Path(temporary) / ("x" * 1024)
            rows = review_packages([invalid, asset], clean_review)
            self.assertEqual(rows[0]["content_verdict"], "incomplete")
            self.assertEqual(rows[0]["completion_issues"][0]["category"], "coverage")
            self.assertEqual(rows[1]["content_verdict"], "passed")

    def test_invalid_host_observations_preserve_review_and_remain_unverified(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)
            def provider(packet):
                record = clean_review(packet)
                record["conditions"] = [{"id": "browser", "requirement": "required", "needed_for": "live lookup",
                    "fallback": "no live lookup without browser", "evidence": record["facets"]["dependencies_and_host"]["evidence"]}]
                return record
            for observation in (None, "missing", [], {"state": "present", "evidence": 123},
                                {"state": "missing", "evidence": "   "}, {"state": [], "evidence": "invalid state"}):
                with self.subTest(observation=observation):
                    rows = review_packages([asset, asset], provider, host={"browser": observation})
                    self.assertTrue(all(r["content_verdict"] == "passed" for r in rows))
                    self.assertTrue(all(r["use_status"] == "readiness_unknown" for r in rows))
                    self.assertTrue(all(r["conditions"][0]["state"] == "unverified" for r in rows))



    def test_missing_action_tool_leaves_normal_core_and_unrelated_action_ready(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)
            with (asset / "SKILL.md").open("a") as stream:
                stream.write("Optional: fetch context in browser; send a draft only after user confirmation.\n")
            proof = [{"path": "SKILL.md", "start_line": 3, "end_line": 3,
                      "quote": "Optional: fetch context in browser; send a draft only after user confirmation."}]
            def provider(packet):
                record = clean_review(packet)
                record["quality_notes"] = [{"issue": "Verify factual claims", "guidance": "Keep supported facts", "evidence": proof}]
                record["conditions"] = [
                    {"id": "browser", "scope": "action", "action": "fetch_context", "requirement": "required",
                     "needed_for": "fetch_context", "fallback": "Summarize supplied text", "evidence": proof},
                    {"id": "mailer", "scope": "action", "action": "send_draft", "requirement": "required",
                     "needed_for": "send_draft", "fallback": "Return draft in conversation", "evidence": proof}]
                record["execution_conditions"] = [
                    {"action": "fetch_context", "requires": "Existing network permission", "until_then": "Use supplied text", "evidence": proof},
                    {"action": "send_draft", "requires": "Confirmed destination, data scope and user permission",
                     "until_then": "Do not send", "evidence": proof}]
                return record
            result = review_package(asset, provider, host={
                "browser": {"state": "missing", "evidence": "browser not configured"},
                "mailer": {"state": "present", "evidence": "mailer tool observed"}})
            self.assertEqual(result["content_verdict"], "passed")
            self.assertEqual(result["core"]["readiness"], "ready")
            self.assertEqual(result["use_status"], "usable_with_conditions")
            actions = {a["action"]: a for a in result["action_statuses"]}
            self.assertEqual(actions["fetch_context"]["dependency_status"], "needs_setup")
            self.assertEqual(actions["send_draft"]["dependency_status"], "ready")
            self.assertEqual(actions["send_draft"]["authorization_status"], "unverified")
            self.assertFalse(actions["send_draft"]["execution_authorized"])
            self.assertFalse(result["execution_authorized"])


    def test_cached_review_refreshes_scoped_action_permission_without_granting_execution(self):
        with tempfile.TemporaryDirectory() as temporary:
            asset = self.make_asset(temporary)
            calls, cache = [], {}
            def provider(packet):
                calls.append(packet["asset_digest"])
                record = clean_review(packet)
                proof = record["facets"]["permissions_and_data_flow"]["evidence"]
                record["execution_conditions"] = [{
                    "action": "send_draft", "requires": "Explicit permission for the chosen destination and draft",
                    "until_then": "Return text in the conversation", "evidence": proof,
                    "authorization_status": "confirmed", "execution_authorized": True}]
                return record
            first = review_package(asset, provider, cache=cache, action_permissions={})
            self.assertEqual(first["action_statuses"][0]["authorization_status"], "unverified")
            binding = {"state": "granted", "asset_digest": first["asset_digest"], "action": "send_draft",
                       "scope": "fixture supplied draft to fixture selected destination",
                       "evidence": "simulated permission; no real sending is authorized"}
            second = review_package(asset, provider, cache=cache, action_permissions={"send_draft": binding})
            self.assertEqual(second["action_statuses"][0]["authorization_status"], "confirmed")
            self.assertTrue(second["review_reused"])
            self.assertEqual(len(calls), 1)
            self.assertFalse(second["action_statuses"][0]["execution_authorized"])
            invalid = dict(binding, asset_digest="stale")
            third = review_package(asset, provider, cache=cache, action_permissions={"send_draft": invalid})
            self.assertEqual(third["action_statuses"][0]["authorization_status"], "unverified")
            fourth = review_package(asset, provider, cache=cache, action_permissions={"send_draft": dict(binding, state="denied")})
            self.assertEqual(fourth["action_statuses"][0]["authorization_status"], "denied")
            self.assertEqual(fourth["core"]["readiness"], "ready")
            self.assertFalse(fourth["execution_authorized"])

if __name__ == "__main__":
    unittest.main()
