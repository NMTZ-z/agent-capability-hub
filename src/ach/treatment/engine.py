"""Pure deterministic aggregation and treatment rules for C1 surfaces."""

from __future__ import annotations

import hashlib
import re
from dataclasses import replace
from typing import Any, Mapping, Sequence

from ach.surfaces import Surface, SurfaceMap, evidence_revision
from ach.surfaces.discovery import markdown_headings

from .model import (
    DependencyEvidence,
    ExcludedRange,
    KnowledgeTreatmentReport,
    KnowledgeUnit,
    Range,
    evidence_revision_for,
    unit_id_for,
)

POLICY_VERSION = "c2-knowledge-treatment-2"
TREATMENT_VERSION = "c2-rules-2"
MAX_MEMBERS = 12
MAX_LINES = 240
_DANGER = frozenset({
    "shell", "network", "external_api", "external_execution", "subprocess", "credentials", "credential_input",
    "installation", "filesystem_write", "filesystem_read", "persistence", "database", "orchestration",
    "nested_agent", "nested_skill", "destructive", "external_mutation", "user_data", "config", "documented_cli",
})
_ALIASES = {
    "fswrite": "filesystem_write", "install": "installation", "credentialinput": "credential_input",
    "credential": "credentials", "token": "credentials", "password": "credentials", "secret": "credentials",
    "external": "external_execution", "mutation": "external_mutation", "cli": "documented_cli",
}
_KNOWN_SIGNALS = _DANGER | set(_ALIASES) | set(_ALIASES.values()) | {"unknown"}
_KNOWLEDGE_ROLES = frozenset({"methodology", "method", "research", "writing", "planning", "review", "analysis", "knowledge", "educational", "checklist", "framework"})
_BOUNDARY_WORDS = {
    "installation": ("install", "installation", "setup", "安装"),
    "deployment": ("deploy", "deployment", "release", "部署"),
    "version": ("version", "版本", "changelog"),
    "disclaimer": ("disclaimer", "warning", "免责声明", "注意事项"),
    "appendix": ("appendix", "附录"),
    "example": ("example", "examples", "示例", "用例"),
    "cli": ("cli", "command line", "命令行", "usage", "用法"),
}
_KNOWLEDGE_WORDS = re.compile(r"\b(method|methodology|step|steps|procedure|research|review|analysis|plan|planning|checklist|framework|write|writing)\b|方法|步骤|研究|审查|分析|规划|清单|框架", re.I)
_HIGH_RISK = re.compile(r"\b(medical|medicine|diagnos(?:e|is)|treatment|dosage|symptom|clinical|legal|law|financial|investment|tax)\b|医疗|医学|诊断|治疗|剂量|症状|临床|法律|投资|金融|税务", re.I)
_ACTION_MARKER = re.compile(r"(?:https?://|\b(?:curl|wget|pip|npm|git|sudo|install|exec|run|subprocess|shell|write|save|delete|remove|credential|password|token|secret|api\s*key|network|socket|persist|database|命令行|安装|执行|写入|保存|删除|凭据|密码|令牌|网络)\b)", re.I)
_UNCLASSIFIED_ACTION = re.compile(r"(?:https?://|\b(?:curl|wget|pip|npm|git|sudo|exec|run\s+(?:the|a|this|command)|subprocess|shell|save\s+(?:to|into)|write\s+(?:to|into)|delete|remove|credential|password|token|secret|api\s*key|network|socket|persist|database|command\s+line|命令行|安装|执行|写入|保存|删除|凭据|密码|令牌|网络)\b)", re.I)


def _descriptor(surface: Surface) -> Mapping[str, object]:
    for item in surface.evidence:
        if item.evidence_type == "document_section":
            return item.descriptor
    return surface.evidence[0].descriptor


def _role(surface: Surface) -> str:
    value = surface.payload.get("semantic_role") or _descriptor(surface).get("semantic_role")
    return value if isinstance(value, str) else "unknown"


def _signals(surface: Surface) -> tuple[str, ...]:
    found: set[str] = set()
    for source in (surface.payload, _descriptor(surface)):
        for key in ("action_signals", "runtime_signals", "security_signals", "signals"):
            values = source.get(key)
            if isinstance(values, Mapping):
                values = [v for nested in values.values() if isinstance(nested, (list, tuple)) for v in nested]
            if isinstance(values, (list, tuple)):
                for value in values:
                    if isinstance(value, str):
                        normalized = _ALIASES.get(value.casefold(), value)
                        found.add(normalized)
                        if normalized not in _KNOWN_SIGNALS:
                            found.add("unknown_signal")
    if any(surface.payload.get(key) or _descriptor(surface).get(key) for key in ("documented_cli_mentions", "documented_cli")):
        found.add("documented_cli")
    if "unknown" in found:
        found.add("unknown_signal")
    return tuple(sorted(found))


def _location(surface: Surface) -> Range | None:
    loc = surface.identity.source_location
    scope = _descriptor(surface).get("observation_scope")
    start = scope.get("start_line") if isinstance(scope, Mapping) else loc.line
    end = scope.get("end_line") if isinstance(scope, Mapping) else loc.end_line
    if not isinstance(start, int) or not isinstance(end, int) or start < 1 or end < start or not isinstance(loc.anchor, str) or not loc.anchor:
        return None
    if isinstance(scope, Mapping) and scope.get("relative_path") != surface.identity.source_path:
        return None
    return Range(surface.identity.source_path, start, end, loc.anchor)


def _hash_from_surface(surface: Surface) -> str | None:
    for item in surface.evidence:
        value = item.descriptor.get("source_file_sha256")
        if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
            return value
    return None


def _error(surface: Surface, reason: str) -> dict[str, object]:
    return {"source_identity": surface.identity.source_identity, "relative_path": surface.identity.source_path, "surface_id": surface.identity.surface_id, "reason": reason}


def _hash_dict(value: Any) -> dict[str, object]:
    return {"sha256": value.sha256, "state": value.state, "reason": value.reason}


def _provenance_snapshot(surfaces: Sequence[Surface]) -> Mapping[str, object]:
    first = surfaces[0].provenance
    snapshot: dict[str, object] = {
        "package": _hash_dict(first.package), "body": _hash_dict(first.body),
        "payload": {"presence": first.payload.presence, "hash": _hash_dict(first.payload.hash), "relative_paths": list(first.payload.relative_paths)},
        "source_revision": {"state": first.source_revision.state, "value": first.source_revision.value, "reason": first.source_revision.reason},
        "extractor_version": first.extractor_version, "policy_version": first.policy_version, "completeness": first.completeness,
    }
    variants = []
    for surface in surfaces[1:]:
        provenance = surface.provenance
        candidate = {"package": _hash_dict(provenance.package), "body": _hash_dict(provenance.body), "payload": {"presence": provenance.payload.presence, "hash": _hash_dict(provenance.payload.hash), "relative_paths": list(provenance.payload.relative_paths)}, "source_revision": {"state": provenance.source_revision.state, "value": provenance.source_revision.value, "reason": provenance.source_revision.reason}, "extractor_version": provenance.extractor_version, "policy_version": provenance.policy_version, "completeness": provenance.completeness}
        if candidate != snapshot:
            variants.append({"surface_id": surface.identity.surface_id, "provenance": candidate})
    if variants:
        snapshot["member_variants"] = variants
    return snapshot


def _heading_kind(title: str) -> str | None:
    lowered = title.casefold()
    for kind, words in _BOUNDARY_WORDS.items():
        if any(word in lowered for word in words):
            return kind
    return None


def _heading_dependency_kind(title: str) -> str | None:
    """Classify ancestor headings even when C1 emitted no surface for them."""
    if _HIGH_RISK.search(title):
        return "high_stakes"
    lowered = title.casefold()
    if any(word in lowered for word in ("orchestrat", "subagent", "nested agent", "调度", "子代理")):
        return "orchestration"
    return None


def _heading_context(raw: bytes | None) -> tuple[dict[int, tuple[int, str]], dict[int, int], int]:
    if not isinstance(raw, bytes):
        return {}, {}, 0
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return {}, {}, 0
    outline = markdown_headings(text)
    by_line = {line: (depth, title.strip()) for line, title, depth in outline}
    parent: dict[int, int] = {}
    stack: list[tuple[int, int]] = []
    for line, _title, depth in outline:
        while stack and stack[-1][0] >= depth:
            stack.pop()
        if stack:
            parent[line] = stack[-1][1]
        stack.append((depth, line))
    return by_line, parent, len(text.splitlines())


def _surface_current(surface: Surface) -> bool:
    expected = evidence_revision(surface)
    return (
        not surface.errors
        and bool(surface.evidence)
        and all(
            item.state in {"discovered", "declared"}
            and item.certainty in {"certain", "probable"}
            and item.evidence_revision == expected
            for item in surface.evidence
        )
    )


def _range_fragments(raw: bytes | None, item: Range, danger: set[str]) -> tuple[tuple[Range, ...], tuple[ExcludedRange, ...], bool]:
    if not danger:
        return (item,), (), True
    if not isinstance(raw, bytes):
        return (), (ExcludedRange(item.relative_path, item.start_line, item.end_line, item.anchor, "mixed_unsafe_content"),), False
    try:
        lines = raw.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        return (), (ExcludedRange(item.relative_path, item.start_line, item.end_line, item.anchor, "mixed_unsafe_content"),), False
    if item.end_line > len(lines):
        return (), (), False
    marked = [bool(_ACTION_MARKER.search(lines[number - 1])) for number in range(item.start_line, item.end_line + 1)]
    if not any(marked):
        return (), (ExcludedRange(item.relative_path, item.start_line, item.end_line, item.anchor, "action_marker_unlocated"),), False
    retained: list[Range] = []
    excluded: list[ExcludedRange] = []
    safe_start: int | None = None
    for offset, is_action in enumerate(marked):
        line_no = item.start_line + offset
        if is_action:
            if safe_start is not None:
                retained.append(Range(item.relative_path, safe_start, line_no - 1, item.anchor))
                safe_start = None
            excluded.append(ExcludedRange(item.relative_path, line_no, line_no, item.anchor, "mixed_unsafe_content"))
        elif safe_start is None:
            safe_start = line_no
    if safe_start is not None:
        retained.append(Range(item.relative_path, safe_start, item.end_line, item.anchor))
    return tuple(retained), tuple(excluded), bool(retained)


def _make_unit(
    surfaces: Sequence[Surface], ranges: Sequence[Range], *, source_hash: str | None, source_state: str,
    hierarchy: bool, adjacency: bool, size_boundary: bool = False, dependency_evidence: Sequence[DependencyEvidence] = (),
    errors: Sequence[str] = (), source_bytes: bytes | None = None, heading_titles: Sequence[str] = (),
    policy_version: str = POLICY_VERSION, treatment_version: str = TREATMENT_VERSION,
) -> KnowledgeUnit:
    first = surfaces[0]
    signals = tuple(sorted({signal for surface in surfaces for signal in _signals(surface)}))
    roles = tuple(sorted({_role(surface) for surface in surfaces}))
    danger = set(signals) & _DANGER
    titles = tuple(heading_titles)
    boundary_kinds = {_heading_kind(title) for title in titles} - {None}
    raw_text = ""
    unit_text = ""
    if isinstance(source_bytes, bytes):
        try:
            raw_text = source_bytes.decode("utf-8")
            source_lines = raw_text.splitlines()
            unit_text = "\n".join(line for item in ranges for line in source_lines[item.start_line - 1:item.end_line])
        except UnicodeDecodeError:
            raw_text = ""
    high_risk = bool(_HIGH_RISK.search(" ".join((*titles, unit_text))))
    fallback_action = bool(_UNCLASSIFIED_ACTION.search(unit_text))
    knowledge_roles = set(roles) & _KNOWLEDGE_ROLES
    inferred_knowledge = bool(knowledge_roles) or bool(_KNOWLEDGE_WORDS.search(" ".join(titles)))
    reasons = set(errors)
    if source_state != "complete":
        reasons.add("source_file_provenance_incomplete")
    if any(not _surface_current(surface) for surface in surfaces):
        reasons.add("member_evidence_unknown")
    if any(_role(surface) == "unknown" for surface in surfaces):
        reasons.add("semantic_role_unknown")
    if size_boundary:
        reasons.add("size_boundary")
    if danger:
        reasons.update(f"signal_{item}" for item in sorted(danger))
    if boundary_kinds:
        reasons.add("document_boundary")
    if high_risk:
        reasons.add("high_stakes")
    if fallback_action:
        reasons.add("unclassified_action_marker")
    if dependency_evidence:
        reasons.add("ancestor_dependency")
    if "unknown_signal" in signals:
        reasons.add("insufficient_evidence")
    retained: list[Range] = list(ranges)
    excluded: list[ExcludedRange] = []
    if boundary_kinds:
        excluded.extend(ExcludedRange(r.relative_path, r.start_line, r.end_line, r.anchor, "document_boundary") for r in ranges)
        retained = []
    elif danger:
        retained = []
        for current, surface in zip(ranges, surfaces):
            part, omitted, located = _range_fragments(source_bytes, current, set(_signals(surface)) & _DANGER)
            retained.extend(part)
            excluded.extend(omitted)
            if not located:
                reasons.add("mixed_unsafe_content")
    valid_knowledge_lines = 0
    if isinstance(source_bytes, bytes):
        try:
            source_lines = source_bytes.decode("utf-8").splitlines()
            valid_knowledge_lines = sum(1 for r in retained for line in source_lines[r.start_line - 1:r.end_line] if line.strip() and not re.match(r"^\s{0,3}#{1,6}(?:\s+.*)?$", line) and not _ACTION_MARKER.search(line))
        except UnicodeDecodeError:
            valid_knowledge_lines = 0
    if valid_knowledge_lines == 0 and retained:
        reasons.add("no_independent_knowledge_body")
        retained = []
    heavy = danger & {"installation", "credentials", "credential_input", "shell", "network", "external_execution", "external_mutation", "destructive", "documented_cli"}
    hard_defer = danger & {"credentials", "credential_input", "destructive", "external_mutation", "orchestration", "nested_agent", "nested_skill"}
    if source_state != "complete" or any(not _surface_current(surface) for surface in surfaces):
        treatment = "unknown"
    elif "unknown_signal" in signals:
        treatment = "unknown"
    elif not ranges:
        treatment = "unknown"
    elif dependency_evidence:
        treatment = "defer"
    elif size_boundary:
        treatment = "defer"
    elif high_risk or hard_defer:
        treatment = "defer"
    elif fallback_action:
        treatment = "defer" if danger else "unknown"
    elif not retained:
        treatment = "defer" if danger else "unknown"
    elif not inferred_knowledge and (danger or boundary_kinds):
        treatment = "defer"
    elif heavy and not retained:
        treatment = "defer"
    elif danger or boundary_kinds:
        treatment = "advisory_candidate" if inferred_knowledge and retained else "defer"
    elif not inferred_knowledge:
        treatment = "unknown"
    else:
        treatment = "defer" if dependency_evidence else "preserve_candidate"
    if treatment == "preserve_candidate" and (danger or excluded or dependency_evidence or high_risk):
        treatment = "advisory_candidate" if retained and inferred_knowledge and not high_risk else "defer"
    if treatment == "preserve_candidate":
        reasons.add("pure_knowledge")
    elif treatment == "advisory_candidate":
        reasons.add("mixed_unsafe_content")
    elif treatment == "defer" and not reasons:
        reasons.add("insufficient_evidence")
    source_hashes = {}
    if source_hash is not None and source_state == "complete":
        from ach.surfaces import HashIdentity
        source_hashes[first.identity.source_path] = HashIdentity(source_hash, "complete")
    elif ranges:
        from ach.surfaces import HashIdentity
        source_hashes[first.identity.source_path] = HashIdentity(None, "unknown", "source bytes unavailable or changed")
    basis = {"file": first.identity.source_path, "hierarchy": hierarchy, "adjacency": adjacency, "role": roles, "signals": signals, "size": size_boundary}
    unit = KnowledgeUnit(
        unit_id="knowledge-unit:v1:" + "0" * 64, source_identity=first.identity.source_identity, primary_source_path=first.identity.source_path,
        member_surface_ids=tuple(sorted(s.identity.surface_id for s in surfaces)), source_ranges=tuple(ranges), retained_ranges=tuple(retained), excluded_ranges=tuple(excluded),
        dependency_evidence=tuple(dependency_evidence), semantic_roles=roles, signals=signals, aggregation_basis=basis,
        member_evidence_revisions={s.identity.surface_id: evidence_revision(s) for s in surfaces}, source_file_hashes=source_hashes,
        treatment=treatment, treatment_reasons=tuple(sorted(reasons or {"insufficient_evidence"})), policy_version=policy_version, treatment_version=treatment_version,
        evidence_revision="0" * 64, provenance_snapshot=_provenance_snapshot(surfaces),
    )
    unit = replace(unit, unit_id=unit_id_for(unit))
    return replace(unit, evidence_revision=evidence_revision_for(unit))


def aggregate_knowledge_units(surface_map: SurfaceMap, source_documents: Mapping[str, bytes], *, package_assessment: object | None = None, policy_version: str = POLICY_VERSION, treatment_version: str = TREATMENT_VERSION) -> KnowledgeTreatmentReport:
    if not isinstance(surface_map, SurfaceMap) or not isinstance(source_documents, Mapping):
        raise TypeError("surface_map and source_documents have invalid types")
    grouped: dict[tuple[str, str], list[Surface]] = {}
    for surface in surface_map.surfaces:
        if surface.identity.surface_kind == "knowledge":
            grouped.setdefault((surface.identity.source_identity, surface.identity.source_path), []).append(surface)
    units: list[KnowledgeUnit] = []
    errors: list[dict[str, object]] = []
    for diagnostic in surface_map.errors:
        errors.append({
            "source_identity": surface_map.source_identity,
            "relative_path": diagnostic.source_location.relative_path,
            "surface_id": "",
            "reason": f"c1:{diagnostic.code}: {diagnostic.reason}",
        })
    for (_source_identity, path), original in sorted(grouped.items()):
        surfaces = sorted(original, key=lambda s: (s.identity.source_location.line or 0, s.identity.source_location.end_line or 0, s.identity.surface_id))
        raw = source_documents.get(path)
        headings, parent_lines, line_count = _heading_context(raw)
        expected = {_hash_from_surface(s) for s in surfaces}
        actual = hashlib.sha256(raw).hexdigest() if isinstance(raw, bytes) else None
        source_state = "complete" if isinstance(raw, bytes) and actual is not None and len(expected) == 1 and actual in expected else "unknown"
        prepared: list[tuple[Surface, Range | None, set[str], tuple[int, str] | None]] = []
        for surface in surfaces:
            item_range = _location(surface)
            fail: set[str] = set()
            if item_range is None:
                fail.add("range_unreconstructable")
            elif item_range.relative_path != path:
                fail.add("source_path_mismatch")
            elif item_range.end_line > line_count:
                fail.add("range_out_of_bounds")
            if not _surface_current(surface):
                fail.add("member_evidence_stale")
            if raw is not None and actual not in expected:
                fail.add("source_file_hash_mismatch")
            prepared.append((surface, item_range, fail, headings.get(item_range.start_line) if item_range else None))
        for index, (_surface, item_range, fail, _heading) in enumerate(prepared):
            if item_range is None:
                continue
            if any(other_range and other_range.start_line <= item_range.end_line and item_range.start_line <= other_range.end_line for other_index, (_other, other_range, _other_fail, _h) in enumerate(prepared) if other_index != index):
                fail.add("overlapping_ranges")
        index = 0
        while index < len(prepared):
            surface, item_range, fail, heading = prepared[index]
            if item_range is None or fail:
                units.append(_make_unit([surface], [] if item_range is None or "range_out_of_bounds" in fail or "overlapping_ranges" in fail else [item_range], source_hash=actual, source_state="unknown", hierarchy=False, adjacency=False, errors=tuple(sorted(fail or {"range_unreconstructable"})), source_bytes=raw, heading_titles=(), policy_version=policy_version, treatment_version=treatment_version))
                errors.extend(_error(surface, reason) for reason in sorted(fail or {"range_unreconstructable"}))
                index += 1
                continue
            batch = [surface]
            ranges = [item_range]
            titles = [heading[1] if heading else ""]
            basis_hierarchy = False
            basis_adjacency = False
            size_boundary = sum(r.end_line - r.start_line + 1 for r in ranges) > MAX_LINES
            while index + len(batch) < len(prepared) and len(batch) < MAX_MEMBERS:
                nxt, nxt_range, nxt_fail, nxt_heading = prepared[index + len(batch)]
                if nxt_range is None or nxt_fail:
                    break
                previous = ranges[-1]
                prev_heading = headings.get(previous.start_line)
                next_kind = _heading_kind(nxt_heading[1]) if nxt_heading else None
                prev_kind = _heading_kind(prev_heading[1]) if prev_heading else None
                adjacent = nxt_range.start_line <= previous.end_line + 1
                repeated = bool(nxt_heading and prev_heading and nxt_heading[1].casefold() == prev_heading[1].casefold())
                danger_pair = bool((set(_signals(nxt)) | set(_signals(batch[-1]))) & _DANGER)
                same_role = _role(nxt) == _role(batch[-1]) and _role(nxt) != "unknown"
                hierarchy = bool(nxt_heading and prev_heading and nxt_heading[0] > prev_heading[0] and parent_lines.get(nxt_range.start_line) == previous.start_line)
                compatible = adjacent and not repeated and not danger_pair and not next_kind and not prev_kind and (same_role or hierarchy)
                total_lines = sum(r.end_line - r.start_line + 1 for r in ranges + [nxt_range])
                if not compatible:
                    break
                if total_lines > MAX_LINES:
                    size_boundary = True
                    break
                batch.append(nxt)
                ranges.append(nxt_range)
                titles.append(nxt_heading[1] if nxt_heading else "")
                basis_adjacency = True
                basis_hierarchy = basis_hierarchy or hierarchy
            dependencies: list[DependencyEvidence] = []
            ancestor_line = parent_lines.get(item_range.start_line)
            while ancestor_line is not None:
                ancestor_heading = headings.get(ancestor_line)
                ancestor_surface = next((candidate for candidate, candidate_range, _failure, _h in prepared if candidate_range and candidate_range.start_line == ancestor_line), None)
                ancestor_signals = set(_signals(ancestor_surface)) if ancestor_surface else set()
                heading_danger = _heading_kind(ancestor_heading[1]) if ancestor_heading else None
                inferred_kind = _heading_dependency_kind(ancestor_heading[1]) if ancestor_heading else None
                dependency_kind = None
                reason = "true heading ancestor carries execution prerequisite"
                if ancestor_signals & _DANGER or heading_danger in {"installation", "deployment", "cli"}:
                    dependency_kind = "ancestor_execution_context"
                elif inferred_kind == "orchestration":
                    dependency_kind = "ancestor_orchestration_context"
                    reason = "true heading ancestor carries orchestration context"
                elif inferred_kind == "high_stakes":
                    dependency_kind = "ancestor_high_stakes_context"
                    reason = "true heading ancestor carries high-stakes context"
                if dependency_kind:
                    parent_range = _location(ancestor_surface) if ancestor_surface else None
                    dependencies.append(DependencyEvidence(dependency_kind, path, parent_range.start_line if parent_range else ancestor_line, parent_range.end_line if parent_range else ancestor_line, reason, ancestor_surface.identity.surface_id if ancestor_surface else None))
                ancestor_line = parent_lines.get(ancestor_line)
            units.append(_make_unit(batch, ranges, source_hash=actual, source_state=source_state, hierarchy=basis_hierarchy, adjacency=basis_adjacency, size_boundary=size_boundary, dependency_evidence=dependencies, source_bytes=raw, heading_titles=titles, policy_version=policy_version, treatment_version=treatment_version))
            index += len(batch)
    return KnowledgeTreatmentReport(tuple(units), tuple(errors), package_assessment)


def treat_knowledge(surface_map: SurfaceMap, source_documents: Mapping[str, bytes], **kwargs: object) -> KnowledgeTreatmentReport:
    return aggregate_knowledge_units(surface_map, source_documents, **kwargs)


def is_unit_current(unit: KnowledgeUnit, surface_map: SurfaceMap, source_documents: Mapping[str, bytes], *, policy_version: str = POLICY_VERSION, treatment_version: str = TREATMENT_VERSION, current_policy_version: str | None = None, current_treatment_version: str | None = None) -> bool:
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    if current_policy_version is not None:
        policy_version = current_policy_version
    if current_treatment_version is not None:
        treatment_version = current_treatment_version
    if unit.treatment == "unknown" or any(value.state != "complete" for value in unit.source_file_hashes.values()) or unit.provenance_snapshot.get("completeness") != "complete":
        return False
    if unit.policy_version != policy_version or unit.treatment_version != treatment_version:
        return False
    report = aggregate_knowledge_units(surface_map, source_documents, policy_version=policy_version, treatment_version=treatment_version)
    current = next((candidate for candidate in report.units if candidate.unit_id == unit.unit_id), None)
    return current is not None and current.evidence_revision == unit.evidence_revision
