"""Original synthetic metadata and bytes only; no source/network/model access."""
import copy
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from ach.maintainer_results import (
    ASSESSMENT_FIELDS, SCHEMA, bind_converted_result, convert_legacy_record, digest,
    evaluate_selection, release_contract, select_release, standard_identity,
    validate_release, validate_result,
)


def file(path, content, mode="100644"):
    return {"path": path, "mode": mode, "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest()}


def evidence_for(record, category, binding):
    evidence = {
        "inventory": {"package": record["package"], "source_commit": record["source_commit"],
                      "tree_oid": record["tree_oid"], "files": copy.deepcopy(binding["complete_files"])},
        "coverage": {"synthetic_historical_coverage": "explicit test evidence"},
    }
    if category == "sanitized":
        evidence["projection"] = {"record_digest": digest(record), "files": copy.deepcopy(binding["readable_files"])}
    pins = {k: digest(v) for k, v in evidence.items()}
    evidence["scope"] = {"record_digest": digest(record), "category": category,
        "readable_files": copy.deepcopy(binding["readable_files"]), "mapping": copy.deepcopy(binding["mapping"]),
        "readable_kind": binding["readable_kind"], "note": binding["scope_note"],
        "inventory_digest": pins["inventory"], "coverage_digest": pins["coverage"],
        "projection_digest": pins.get("projection")}
    pins["scope"] = digest(evidence["scope"])
    for kind, value in pins.items():
        binding[{"inventory": "inventory_evidence_digest", "coverage": "coverage_evidence_digest",
                 "scope": "scope_evidence_digest", "projection": "projection_evidence_digest"}[kind]] = value
    return {"evidence": evidence, "pinned_evidence_digests": pins}


def fixture(item_id="skills/synthetic", category="original"):
    standard = standard_identity()
    record = {
        "package": item_id, "source_commit": "a" * 40, "tree_oid": "b" * 40,
        "standard_version": standard["version"], "standard_digest": standard["digest"],
        "reviewer": "synthetic-test-reviewer", "decision": "synthetic_declared_guidance_with_conditions",
        "full_text_review_complete": category == "original",
        "genuine_core": "Summarize text supplied by the user.",
        "risks": [], "action_conditions": [{"action": "publish", "requires": "separate user permission"}],
        "quality_gaps": [], "dependencies_and_host": "Text input required; host state unobserved.",
        "attachments": [{"role": "retained_not_readable", "path": "asset.bin"}],
        "unread_scope": "The retained attachment is not readable guidance.",
        "rights": {"scope": "original synthetic fixture"},
        "facets_reviewed": ["synthetic historical field; not native facets"],
        "runtime_observed": False, "execution_authorized": False,
    }
    draft = convert_legacy_record(record, category=category, expected_record_digest=digest(record))
    full = [file("GUIDE.md", b"Summarize supplied text.\n"), file("asset.bin", b"\x00retained inert fixture")]
    readable = [copy.deepcopy(full[0])]
    if category == "sanitized":
        readable = [file("GUIDE.md", b"Existing synthetic sanitized artifact.\n")]
    binding = {
        "complete_files": full, "readable_files": readable,
        "readable_kind": "sanitized_artifact" if category == "sanitized" else "unchanged_files",
        "mapping": {"GUIDE.md": "GUIDE.md"}, "inventory_evidence_digest": digest(full),
        "coverage_evidence_digest": digest({"historical": "synthetic coverage"}),
        "scope_evidence_digest": digest({"historical": "synthetic explicit scope"}),
        "scope_record_digest": digest(record), "scope_note": record["unread_scope"],
        "projection_evidence_digest": digest(readable) if category == "sanitized" else None,
    }
    proof = evidence_for(record, category, binding)
    result = bind_converted_result(draft, binding, publication_reviewed=True, **proof)
    return record, draft, binding, result


def manifest(results=None, exceptions=None):
    if results is None:
        results = [fixture()[3], fixture("experts/synthetic", "scope_limited")[3]]
    return {"schema": SCHEMA, "release_id": "synthetic-release-1", "publisher": "Synthetic maintainer",
            "statement": "Test declaration, not certification or an action permission.",
            "method": {"version": "synthetic-method-1", "digest": digest({"method": "synthetic"})},
            "source": {"repository": "https://example.invalid/synthetic", "commit": "a" * 40},
            "standard": standard_identity(), "results": results, "exceptions": exceptions or []}


def observations(m):
    return {r["id"]: {"source": copy.deepcopy(r["source"]),
                       "complete_files": copy.deepcopy(r["binding"]["complete_files"]),
                       "readable_files": copy.deepcopy(r["binding"]["readable_files"])} for r in m["results"]}


def choice(m, accepted=True):
    return select_release(m, expected_digest=digest(m), accepted=accepted,
                          selected_ids=[x["id"] for x in m["results"] + m["exceptions"]])


class MaintainerResultsTests(unittest.TestCase):
    def test_conversion_preserves_original_claims_without_native_review_fabrication(self):
        record, draft, _, result = fixture()
        self.assertEqual(draft["historical_record"], record)
        self.assertEqual(result["historical"]["assessment"], {k: record[k] for k in ASSESSMENT_FIELDS if k in record})
        self.assertEqual(result["historical"]["decision"], record["decision"])
        self.assertNotIn("facets", result)
        self.assertNotIn("human_signed", result)
        self.assertFalse(result["conversion"]["semantic_review_performed"])
        record["risks"].append("later caller mutation")
        self.assertEqual(draft["historical_record"]["risks"], [])

    def test_missing_evidence_is_pending_and_hold_skip_never_inspect_record(self):
        self.assertEqual(convert_legacy_record(None, category="original", expected_record_digest=None)["state"], "pending_restore")
        for category in ("hold", "skip"):
            self.assertEqual(convert_legacy_record(object(), category=category, expected_record_digest=None)["state"], "excluded")
        record, _, _, _ = fixture()
        del record["action_conditions"]
        result = convert_legacy_record(record, category="original", expected_record_digest=digest(record))
        self.assertEqual(result["state"], "pending_evidence")
        self.assertEqual(result["missing_fields"], ["action_conditions"])
        self.assertNotIn("action_conditions", result["historical_record"])

    def test_historical_schema_variants_are_preserved_without_inventing_missing_fields(self):
        record, _, binding, _ = fixture(category="scope_limited")
        for key in ("quality_gaps", "dependencies_and_host", "attachments", "unread_scope", "rights", "facets_reviewed"):
            del record[key]
        record.update(quality_limits=["synthetic historical limit"], rights_cleared=False,
                      unread_ranges=[{"path": "asset.bin", "reason": "not reviewed"}], scope_reason="Bounded historical scope")
        draft = convert_legacy_record(record, category="scope_limited", expected_record_digest=digest(record))
        self.assertEqual(draft["state"], "pending_scope_binding")
        binding["scope_record_digest"] = digest(record)
        proof = evidence_for(record, "scope_limited", binding)
        result = bind_converted_result(draft, binding, publication_reviewed=True, **proof)
        self.assertEqual(result["historical"]["assessment"]["unread_ranges"], record["unread_ranges"])
        self.assertNotIn("dependencies_and_host", result["historical"]["assessment"])
        self.assertNotIn("rights", result["historical"]["assessment"])
        record["unknown_historical_condition"] = "must not be silently lost"
        draft = convert_legacy_record(record, category="scope_limited", expected_record_digest=digest(record))
        self.assertEqual(draft["state"], "pending_evidence")
        self.assertEqual(draft["unmapped_fields"], ["unknown_historical_condition"])

    def test_record_hash_standard_source_and_fullness_cannot_be_relabelled(self):
        record = fixture()[0]
        for field, value in (("standard_digest", "0" * 64), ("source_commit", "main"),
                             ("full_text_review_complete", False), ("reviewer", "")):
            changed = copy.deepcopy(record)
            changed[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                convert_legacy_record(changed, category="original", expected_record_digest=digest(changed))
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            convert_legacy_record(record, category="original", expected_record_digest="0" * 64)

    def test_scope_binding_requires_explicit_publication_and_unchanged_draft(self):
        record, draft, binding, _ = fixture()
        proof = evidence_for(record, "original", binding)
        with self.assertRaises(ValueError):
            bind_converted_result(draft, binding, **proof)
        draft["semantic_review_performed"] = True
        with self.assertRaises(ValueError):
            bind_converted_result(draft, binding, publication_reviewed=True, **proof)

    def test_binding_cannot_reuse_old_record_with_changed_files_or_new_scope(self):
        record, draft, binding, _ = fixture()
        proof = evidence_for(record, "original", binding)
        for change in ("files", "scope", "evidence", "pin", "inventory_source"):
            b, p = copy.deepcopy(binding), copy.deepcopy(proof)
            if change == "files": b["complete_files"][0]["sha256"] = "0" * 64
            elif change == "scope": b["scope_note"] = "Broadened scope not present in evidence"
            elif change == "evidence": p["evidence"]["coverage"] = {"changed": True}
            elif change == "pin": p["pinned_evidence_digests"]["scope"] = "0" * 64
            else:
                p["evidence"]["inventory"]["tree_oid"] = "c" * 40
                h = digest(p["evidence"]["inventory"])
                p["pinned_evidence_digests"]["inventory"] = b["inventory_evidence_digest"] = h
            with self.subTest(change=change), self.assertRaises(ValueError):
                bind_converted_result(draft, b, publication_reviewed=True, **p)

    def test_complete_and_readable_inventories_remain_distinct_and_immutable(self):
        _, _, binding, result = fixture()
        self.assertEqual(len(result["binding"]["complete_files"]), 2)
        self.assertEqual(len(result["binding"]["readable_files"]), 1)
        binding["complete_files"].clear()
        self.assertEqual(len(result["binding"]["complete_files"]), 2)

    def test_unsupported_paths_links_duplicates_and_partial_byte_projection_refused(self):
        result = fixture()[3]
        for path in ("../outside", "/absolute", "x//y", "x/./y", "x\\y", "x\x00y"):
            changed = copy.deepcopy(result)
            changed["binding"]["complete_files"][0]["path"] = path
            with self.subTest(path=path), self.assertRaises(ValueError):
                validate_result(changed)
        for change in ("symlink", "duplicate", "range"):
            changed = copy.deepcopy(result)
            if change == "symlink":
                changed["binding"]["complete_files"][0]["mode"] = "120000"
            elif change == "duplicate":
                changed["binding"]["complete_files"].append(changed["binding"]["complete_files"][0])
            else:
                changed["binding"]["readable_files"][0]["ranges"] = [[0, 1]]
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_result(changed)

    def test_sanitized_requires_artifact_evidence_and_does_not_change_full_inventory(self):
        result = fixture(category="sanitized")[3]
        self.assertNotEqual(result["binding"]["readable_files"][0]["sha256"], result["binding"]["complete_files"][0]["sha256"])
        validate_result(result)
        result["binding"]["projection_evidence_digest"] = None
        with self.assertRaises(ValueError):
            validate_result(result)

    def test_scope_must_bind_original_record_and_preserve_unchanged_bytes(self):
        result = fixture(category="scope_limited")[3]
        for field, value in (("scope_record_digest", "0" * 64), ("coverage_evidence_digest", "")):
            changed = copy.deepcopy(result)
            changed["binding"][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate_result(changed)
        result["binding"]["readable_files"][0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "differs"):
            validate_result(result)

    def test_explicit_choice_rejects_defaults_ambiguous_scope_and_wrong_displayed_digest(self):
        m = manifest()
        for accepted, selected, expected in (("yes", ["skills/synthetic"], digest(m)),
            (True, [], digest(m)), (True, ["unknown"], digest(m)),
            (True, ["skills/synthetic"] * 2, digest(m)), (True, ["skills/synthetic"], "0" * 64)):
            with self.subTest(accepted=accepted, selected=selected), self.assertRaises(ValueError):
                select_release(m, expected_digest=expected, selected_ids=selected, accepted=accepted)
        self.assertEqual(evaluate_selection(m, choice(m, False), observations(m))["eligible_count"], 0)

    def test_receipt_is_pinned_to_manifest_release_standard_method_and_scope(self):
        m = manifest()
        receipt = choice(m)
        for field, value in (("release_id", "new-version"), ("publisher", "other-publisher"),
                             ("method", {"version": "other", "digest": "0" * 64})):
            changed = copy.deepcopy(m)
            changed[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                evaluate_selection(changed, receipt, observations(changed))
        changed_receipt = copy.deepcopy(receipt)
        changed_receipt["action_permissions_granted"] = True
        with self.assertRaises(ValueError):
            evaluate_selection(m, changed_receipt, observations(m))
        changed = copy.deepcopy(m)
        changed["standard"]["digest"] = "0" * 64
        with self.assertRaises(ValueError):
            validate_release(changed)

    def test_per_item_content_attachment_path_mode_missing_extra_and_source_changes_fail_only_that_item(self):
        m = manifest()
        for kind in ("byte", "retained_attachment", "path", "mode", "missing", "extra", "source", "projection"):
            observed = observations(m)
            target = observed["skills/synthetic"]
            if kind == "byte": target["complete_files"][0]["sha256"] = "0" * 64
            elif kind == "retained_attachment": target["complete_files"][1]["sha256"] = "0" * 64
            elif kind == "path": target["complete_files"][0]["path"] = "DIFFERENT.md"
            elif kind == "mode": target["complete_files"][0]["mode"] = "100755"
            elif kind == "missing": target["complete_files"].pop()
            elif kind == "extra": target["complete_files"].append(file("z-extra", b"extra"))
            elif kind == "source": target["source"]["commit"] = "c" * 40
            else: target["readable_files"][0]["sha256"] = "0" * 64
            with self.subTest(kind=kind):
                output = evaluate_selection(m, choice(m), observed)
                states = {x["id"]: x["state"] for x in output["items"]}
                self.assertEqual(states["skills/synthetic"], "binding_mismatch")
                self.assertEqual(states["experts/synthetic"], "eligible_for_future_admission")
                self.assertEqual(output["eligible_count"], 1)

    def test_more_than_ten_and_both_types_with_honest_exceptions(self):
        results = [fixture(f"skills/item-{i:02d}")[3] for i in range(12)] + [fixture("experts/one")[3]]
        exceptions = [{"id": f"experts/{cat}", "category": cat,
                       "state": "excluded" if cat in {"hold", "skip"} else "pending_restore",
                       "reason": "synthetic explicit exception", "evidence_digest": digest({"cat": cat})}
                      for cat in ("hold", "skip", "sanitized")]
        m = manifest(results, exceptions)
        output = evaluate_selection(m, choice(m), observations(m))
        self.assertEqual(len(output["items"]), 16)
        self.assertEqual(output["eligible_count"], 13)
        self.assertEqual(output["content_enabled_count"], 0)
        for item in output["items"]:
            self.assertFalse(item["execution_authorized"])
            self.assertFalse(item["content_enabled"])
            self.assertFalse(item["filesystem_verified"])
            self.assertEqual(item["dependency_readiness"], "unverified")

    def test_duplicate_or_mixed_source_and_hold_in_result_cannot_be_smuggled(self):
        for mutation in ("duplicate", "mixed", "hold"):
            m = manifest()
            if mutation == "duplicate": m["results"].append(copy.deepcopy(m["results"][0]))
            elif mutation == "mixed": m["results"][0]["source"]["commit"] = "c" * 40
            else: m["results"][0]["category"] = "hold"
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                validate_release(m)

    def test_serialized_choice_reusable_and_decline_revokes_eligibility_without_io(self):
        m = manifest()
        persisted = json.loads(json.dumps(choice(m)))
        with patch("pathlib.Path.open", side_effect=AssertionError("unexpected filesystem access")):
            self.assertEqual(evaluate_selection(m, persisted, observations(m))["eligible_count"], 2)
            withdrawn = select_release(m, expected_digest=digest(m), selected_ids=persisted["selected_ids"], accepted=False)
            self.assertEqual(evaluate_selection(m, withdrawn, observations(m))["eligible_count"], 0)
            self.assertEqual(evaluate_selection(m, persisted, {})["eligible_count"], 0)

    def test_read_only_mcp_contract_is_discoverable_but_does_not_claim_admission(self):
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(sys.modules, dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), fake_mcp_modules()))):
                server = create_server(Path(tmp) / "data")
            contract = server.tools["get_maintainer_release_contract"]()
            self.assertEqual(contract, release_contract())
            self.assertIn("library_admission", contract["not_implemented"])
            self.assertIn("get_maintainer_release_contract", server.tools["get_capability_read_contract"]()["other_read_tools"])
            self.assertEqual(server.tools["get_package_import_contract"]()["maintainer_results"]["stage"], "AB_experimental")
