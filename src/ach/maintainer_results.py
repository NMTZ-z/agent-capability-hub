"""Pure, experimental maintainer-result contracts (A/B only).

No network, filesystem, reviewer, library admission or permission changes. The
publisher remains responsible for the truth of its assessment and scope mapping.
Digests verify binding, not authorship, semantic safety or redistribution rights.
"""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import PurePosixPath
import re

from .package_review import STANDARD


SCHEMA = "ach.maintainer-results/1"
CONVERTER = "ach.legacy-metadata-converter/1"
CATEGORIES = {"original", "sanitized", "scope_limited", "hold", "skip"}
ASSESSMENT_FIELDS = (
    "genuine_core", "risks", "action_conditions", "quality_gaps", "dependencies_and_host",
    "attachments", "unread_scope", "rights", "facets_reviewed",
    "quality_limits", "rights_cleared", "unread_ranges", "scope_reason", "scope_gap_ledger",
    "sensitivity_classification", "shared_backend_reading", "prior_conditions", "prior_review_examples",
    "retained_reference_subset", "sensitive_hold", "prior_evidence_reuse", "exact_unread_ranges",
    "unread_scope_reason", "role_decision_complete", "source_material_complete", "runtime_observed",
    "source_executed", "execution_authorized", "historical_hold_reason_recovered", "review_origin",
    "supersedes_current_old_hold",
)
REQUIRED_ASSESSMENT_FIELDS = {"genuine_core", "risks", "action_conditions"}
IDENTITY_FIELDS = {"package", "source_commit", "tree_oid", "standard_version", "standard_digest",
                   "reviewer", "decision", "full_text_review_complete", "source_inventory", "reading_coverage"}


def digest(value):
    """Canonical JSON SHA256; deliberately distinct from Git tree/blob IDs."""
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _hash(value, length=64):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{%d}" % length, value) is not None


def _path(value):
    _require(_text(value) and "\\" not in value and "\x00" not in value, "invalid relative path")
    path = PurePosixPath(value)
    _require(not path.is_absolute() and all(p not in {"", ".", ".."} for p in value.split("/")),
             "invalid relative path")
    return value


def _identity(package):
    parts = _path(package).split("/")
    _require(len(parts) == 2 and parts[0] in {"skills", "experts"}, "typed package ID required")
    return "skill" if parts[0] == "skills" else "expert"


def _inventory(files):
    _require(isinstance(files, list), "file inventory must be a list")
    paths = set()
    for file in files:
        _require(isinstance(file, dict) and set(file) == {"path", "mode", "bytes", "sha256"},
                 "exact file identity fields required")
        path = _path(file["path"])
        _require(path not in paths, "duplicate file identity")
        paths.add(path)
        _require(file["mode"] in {"100644", "100755"}, "only regular files supported in A/B")
        _require(type(file["bytes"]) is int and file["bytes"] >= 0 and _hash(file["sha256"]),
                 "invalid file size or SHA256")
    _require([f["path"] for f in files] == sorted(paths), "inventory must be sorted")
    return {f["path"]: f for f in files}


def standard_identity():
    return {"version": STANDARD["version"], "digest": digest(STANDARD)}


def convert_legacy_record(record, *, category, expected_record_digest):
    """Preserve a historical record, without inferring scope or a new verdict.

    This PRIVATE draft is not a publishable result. Missing records stay pending;
    hold/skip are not read or converted. The caller passes already authorized
    metadata; this function never opens its paths or follows its instructions.
    """
    _require(category in CATEGORIES, "unknown historical category")
    if category in {"hold", "skip"}:
        return {"converter": CONVERTER, "state": "excluded", "category": category,
                "semantic_review_performed": False}
    if record is None:
        return {"converter": CONVERTER, "state": "pending_restore", "category": category,
                "semantic_review_performed": False}
    _require(isinstance(record, dict) and _hash(expected_record_digest), "record identity required")
    _require(digest(record) == expected_record_digest, "historical record digest mismatch")
    _identity(record.get("package"))
    _require(_hash(record.get("source_commit"), 40) and _hash(record.get("tree_oid"), 40),
             "fixed source commit and tree required")
    _require({"version": record.get("standard_version"), "digest": record.get("standard_digest")}
             == standard_identity(), "historical standard mismatch; compatibility work required")
    _require(_text(record.get("reviewer")) and _text(record.get("decision")), "original reviewer and decision required")
    _require(type(record.get("full_text_review_complete")) is bool, "explicit coverage claim required")
    _require(category != "original" or record["full_text_review_complete"],
             "partial record cannot be relabeled as full original")
    missing = sorted(REQUIRED_ASSESSMENT_FIELDS - set(record))
    unmapped = sorted(set(record) - IDENTITY_FIELDS - set(ASSESSMENT_FIELDS))
    return {"converter": CONVERTER, "state": "pending_evidence" if missing or unmapped else "pending_scope_binding",
            "category": category, "record_digest": expected_record_digest,
            "historical_record": copy.deepcopy(record), "missing_fields": missing,
            "unmapped_fields": unmapped,
            "semantic_review_performed": False, "publication_review_required": True}


def bind_converted_result(draft, binding, *, evidence, pinned_evidence_digests, publication_reviewed=False):
    """Bind an explicitly supplied maintainer scope, never manufacture one.

    A publisher must supply existing scope/coverage/artifact evidence and review
    the selected metadata for publication. This is a declaration under that
    publisher's responsibility, not a new semantic review or proof of safety.
    """
    _require(publication_reviewed is True, "publication metadata selection must be explicit")
    _require(isinstance(draft, dict) and draft.get("converter") == CONVERTER,
             "supported conversion draft required")
    record = draft.get("historical_record")
    checked = convert_legacy_record(record, category=draft["category"],
                                    expected_record_digest=draft.get("record_digest"))
    _require(checked == draft and checked["state"] == "pending_scope_binding",
             "incomplete or modified conversion draft")
    _require(isinstance(binding, dict), "explicit scope binding required")
    _validate_binding_evidence(record, draft["category"], binding, evidence, pinned_evidence_digests)
    result = {
        "id": record["package"], "type": _identity(record["package"]),
        "source": {"commit": record["source_commit"], "tree_oid": record["tree_oid"]},
        "standard": standard_identity(), "category": draft["category"], "state": "bound",
        "historical": {"record_digest": draft["record_digest"], "reviewer": record["reviewer"],
                       "decision": record["decision"], "full_text_review_complete": record["full_text_review_complete"],
                       "assessment": {f: copy.deepcopy(record[f]) for f in ASSESSMENT_FIELDS if f in record}},
        "conversion": {"id": CONVERTER, "semantic_review_performed": False},
        "binding": copy.deepcopy(binding),
    }
    validate_result(result)
    return result


def _validate_binding_evidence(record, category, binding, evidence, pinned):
    """Require actual metadata objects against independently pinned identities.

    The pin set must come from the operator's verified recovery ledger, never
    from a source package. This checks mechanical correspondence, not whether
    the original reviewer understood the evidence. No absent scope is inferred.
    """
    kinds = {"inventory", "coverage", "scope"} | ({"projection"} if category == "sanitized" else set())
    _require(isinstance(evidence, dict) and set(evidence) == kinds
             and isinstance(pinned, dict) and set(pinned) == kinds, "complete evidence objects and independent pins required")
    fields = {"inventory": "inventory_evidence_digest", "coverage": "coverage_evidence_digest",
              "scope": "scope_evidence_digest", "projection": "projection_evidence_digest"}
    for kind in kinds:
        _require(_hash(pinned[kind]) and digest(evidence[kind]) == pinned[kind]
                 and binding.get(fields[kind]) == pinned[kind], "evidence object or pin mismatch: " + kind)
    inventory = evidence["inventory"]
    _require(isinstance(inventory, dict) and set(inventory) == {"package", "source_commit", "tree_oid", "files"},
             "normalized inventory identity required")
    _require(all(inventory[k] == record[k] for k in ("package", "source_commit", "tree_oid")),
             "inventory belongs to a different historical source")
    _require(inventory["files"] == binding.get("complete_files"), "complete files differ from pinned inventory")
    scope = evidence["scope"]
    expected = {"record_digest": digest(record), "category": category,
                "readable_files": binding.get("readable_files"), "mapping": binding.get("mapping"),
                "readable_kind": binding.get("readable_kind"), "note": binding.get("scope_note"),
                "inventory_digest": pinned["inventory"], "coverage_digest": pinned["coverage"],
                "projection_digest": pinned.get("projection")}
    _require(scope == expected, "readable scope differs from pinned historical scope mapping")
    if category == "sanitized":
        _require(evidence["projection"] == {"record_digest": digest(record), "files": binding.get("readable_files")},
                 "sanitized projection differs from pinned artifact metadata")


def validate_result(result):
    _require(isinstance(result, dict), "result must be an object")
    _require(set(result) == {"id", "type", "source", "standard", "category", "state", "historical", "conversion", "binding"},
             "unexpected or missing result fields")
    _require(_identity(result["id"]) == result["type"], "capability type mismatch")
    source = result["source"]
    _require(isinstance(source, dict) and set(source) == {"commit", "tree_oid"}
             and _hash(source["commit"], 40) and _hash(source["tree_oid"], 40), "invalid source identity")
    _require(result["standard"] == standard_identity(), "unsupported standard")
    _require(result["category"] in {"original", "sanitized", "scope_limited"} and result["state"] == "bound",
             "only explicitly bound non-excluded results may be eligible")
    historical = result["historical"]
    _require(isinstance(historical, dict) and set(historical) == {
        "record_digest", "reviewer", "decision", "full_text_review_complete", "assessment"}, "historical fields required")
    _require(_hash(historical["record_digest"]) and _text(historical["reviewer"]) and _text(historical["decision"]),
             "historical record identity required")
    _require(type(historical["full_text_review_complete"]) is bool, "explicit historical coverage required")
    _require(result["category"] != "original" or historical["full_text_review_complete"], "partial original refused")
    _require(isinstance(historical["assessment"], dict)
             and REQUIRED_ASSESSMENT_FIELDS <= set(historical["assessment"]) <= set(ASSESSMENT_FIELDS),
             "preserve available historical fields; do not invent missing facets, dependencies or rights")
    _require(result["conversion"] == {"id": CONVERTER, "semantic_review_performed": False}, "conversion is not a new review")
    b = result["binding"]
    _require(isinstance(b, dict) and set(b) == {"complete_files", "readable_files", "readable_kind", "mapping",
        "inventory_evidence_digest", "coverage_evidence_digest", "scope_evidence_digest", "scope_record_digest",
        "scope_note", "projection_evidence_digest"}, "explicit complete/readable scope and evidence required")
    full, readable = _inventory(b["complete_files"]), _inventory(b["readable_files"])
    _require(bool(full) and bool(readable), "empty inventory is not an enabled capability")
    for field in ("inventory_evidence_digest", "coverage_evidence_digest", "scope_evidence_digest"):
        _require(_hash(b[field]), "missing scope/coverage evidence identity")
    _require(b["scope_record_digest"] == historical["record_digest"], "scope belongs to a different review")
    _require(_text(b["scope_note"]), "explicit readable and excluded scope description required")
    mapping = b["mapping"]
    _require(isinstance(mapping, dict) and set(mapping) == set(readable), "map every readable file exactly once")
    for path, original in mapping.items():
        _require(isinstance(original, str) and original in full, "projection must identify its retained original")
    if result["category"] == "sanitized":
        _require(b["readable_kind"] == "sanitized_artifact" and _hash(b["projection_evidence_digest"]),
                 "sanitized bytes need an existing artifact evidence identity")
    else:
        _require(b["readable_kind"] == "unchanged_files" and b["projection_evidence_digest"] is None,
                 "A/B supports whole unchanged files only; partial-byte scope remains pending")
        for path, original in mapping.items():
            _require(all(readable[path][k] == full[original][k] for k in ("bytes", "sha256", "mode")),
                     "unchanged readable content differs from retained original")
    return result


def validate_release(manifest):
    from .review_catalog import is_review_choice, validate as validate_review_choice
    if is_review_choice(manifest):
        return validate_review_choice(manifest)
    from .maintainer_declarations import is_declaration, validate
    if is_declaration(manifest):
        return validate(manifest)
    _require(isinstance(manifest, dict) and set(manifest) == {
        "schema", "release_id", "publisher", "statement", "method", "source", "standard", "results", "exceptions"},
        "exact release manifest fields required")
    _require(manifest["schema"] == SCHEMA, "unsupported release schema")
    for key in ("release_id", "publisher", "statement"):
        _require(_text(manifest[key]), "release identification and statement required")
    method, source = manifest["method"], manifest["source"]
    _require(isinstance(method, dict) and set(method) == {"version", "digest"}
             and _text(method["version"]) and _hash(method["digest"]), "method version and digest required")
    _require(isinstance(source, dict) and set(source) == {"repository", "commit"}
             and _text(source["repository"]) and _hash(source["commit"], 40), "fixed source identity required")
    _require(manifest["standard"] == standard_identity(), "release standard mismatch")
    _require(isinstance(manifest["results"], list) and isinstance(manifest["exceptions"], list), "item lists required")
    ids = set()
    for item in manifest["results"]:
        validate_result(item)
        _require(item["source"]["commit"] == source["commit"], "mixed source commits")
        _require(item["id"] not in ids, "duplicate result ID")
        ids.add(item["id"])
    for item in manifest["exceptions"]:
        _require(isinstance(item, dict) and set(item) == {"id", "category", "state", "reason", "evidence_digest"},
                 "explicit exception fields required")
        _identity(item["id"])
        _require(item["id"] not in ids, "duplicate result/exception ID")
        ids.add(item["id"])
        _require(item["category"] in CATEGORIES and _text(item["reason"]), "exception category and reason required")
        _require(item["state"] in {"pending_restore", "pending_binding", "excluded"}, "unknown exception state")
        _require(item["category"] not in {"hold", "skip"} or item["state"] == "excluded", "hold/skip must stay excluded")
        _require(_hash(item["evidence_digest"]), "exception must bind its index or record")
    return manifest


def select_release(manifest, *, expected_digest, selected_ids, accepted):
    """Return a pure selection receipt; caller supplies the actual user choice.

    This cannot authenticate a human or publisher and grants no capabilities.
    It deliberately requires a pinned manifest digest and exact selected IDs.
    """
    validate_release(manifest)
    _require(type(accepted) is bool, "explicit true/false choice required")
    _require(digest(manifest) == expected_digest, "release digest differs from the displayed selection")
    known = {x["id"] for x in manifest["results"] + manifest["exceptions"]}
    _require(isinstance(selected_ids, list) and bool(selected_ids)
             and all(isinstance(x, str) for x in selected_ids)
             and len(set(selected_ids)) == len(selected_ids) and set(selected_ids) <= known,
             "choose exact nonduplicate IDs from this release")
    return {"schema": "ach.release-selection/1", "release_id": manifest["release_id"],
            "manifest_digest": expected_digest, "selected_ids": sorted(selected_ids), "accepted": accepted,
            "action_permissions_granted": False, "persists_or_enables_content": False}


def evaluate_selection(manifest, selection, observations):
    """Check supplied inventory observations per item; never read or enable bytes.

    The future acquisition/reader must independently obtain these observations
    from safe file reads. Caller claims are NOT a filesystem verification.
    """
    _require(isinstance(selection, dict), "selection receipt required")
    expected = select_release(manifest, expected_digest=selection.get("manifest_digest"),
                              selected_ids=selection.get("selected_ids"), accepted=selection.get("accepted"))
    _require(selection == expected, "selection receipt modified or belongs to another release")
    _require(isinstance(observations, dict), "per-item observations required")
    results = {x["id"]: x for x in manifest["results"]}
    exceptions = {x["id"]: x for x in manifest["exceptions"]}
    output = []
    for item_id in selection["selected_ids"]:
        item = {"id": item_id, "type": _identity(item_id), "content_enabled": False,
                "dependency_readiness": "unverified", "execution_authorized": False,
                "filesystem_verified": False}
        if not selection["accepted"]:
            item.update(state="not_selected_for_trust", download_state="not_observed")
        elif item_id in exceptions:
            exception = exceptions[item_id]
            item.update(state=exception["state"], reason=exception["reason"], download_state="not_observed")
        elif item_id not in observations:
            item.update(state="needs_content_observation", download_state="not_observed")
        else:
            observed, result = observations[item_id], results[item_id]
            try:
                _require(isinstance(observed, dict) and set(observed) == {"source", "complete_files", "readable_files"},
                         "exact source and inventory observations required")
                _inventory(observed["complete_files"])
                _inventory(observed["readable_files"])
                _require(observed["source"] == result["source"], "source identity changed")
                for field in ("complete_files", "readable_files"):
                    _require(observed[field] == result["binding"][field], field + " changed")
                item.update(state="eligible_for_future_admission", download_state="inventory_claim_matches",
                            result_digest=digest(result))
            except (ValueError, TypeError, KeyError) as error:
                item.update(state="binding_mismatch", reason=str(error), download_state="observation_rejected")
        output.append(item)
    return {"stage": "AB_validation_only", "items": output, "content_enabled_count": 0,
            "eligible_count": sum(x["state"] == "eligible_for_future_admission" for x in output),
            "action_permissions_granted": False}


def release_contract():
    return {
        "declaration_schema": "ach.maintainer-declaration/1",
        "declaration_mode": "Explicit publisher self-review; no fabricated historical evidence; primary guidance only",
        "contract_id": SCHEMA, "contract_version": "0.1.0", "stage": "AB_experimental",
        "available": ["pure_legacy_conversion_draft", "explicit_scope_validation", "pinned_release_selection",
                      "per_item_inventory_comparison"],
        "implementation_scope": "This pure A/B module only; see get_maintainer_library_contract for C local trials",
        "not_implemented": ["bulk_download", "persistent_trust", "library_admission", "scoped_reader", "migration"],
        "standard": standard_identity(), "supported_types": ["skill", "expert"],
        "selection": "actual user choice of displayed release ID + canonical SHA256 + exact item IDs; no future-version trust",
        "publisher_trust": "user-chosen publisher statement, not certification; hashes do not authenticate authorship",
        "record_conversion": "preserve original assessment; missing evidence stays pending; no new semantic review",
        "scope": "complete retained inventory and readable inventory are separate; A/B unchanged whole files or evidenced sanitized artifacts; partial-byte scopes pending",
        "content_change": "any per-item source, retained file or readable projection mismatch invalidates that item",
        "exceptions": "hold/skip remain excluded; unresolved evidence is pending, not a failure verdict",
        "observations": "pure comparisons consume caller observations; a future safe reader must verify real bytes",
        "states": ["discovered", "obtained", "binding_matched", "content_enabled", "dependency_readiness", "action_authorization"],
        "no_automatic_enablement": True, "no_action_permissions": True, "recommended_ten_is_not_capacity": True,
    }
