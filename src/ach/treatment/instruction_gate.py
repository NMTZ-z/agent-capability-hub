"""Small deterministic gate for instruction semantics in knowledge Units.

This layer is deliberately independent from C2 treatment and C3 source class.
It consumes a materialized Unit and optional caller supplied source text; it
never reads a tree, executes content, calls a model, or changes the Unit.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Literal, Mapping

from ach.surfaces.discovery import markdown_headings
from ach.surfaces.model import _canonical_bytes, _freeze, _thaw

from .model import KnowledgeUnit, Range
from .source_gate import SourceGateResult, gate_knowledge_unit

InstructionSemantics = Literal[
    "methodology", "domain_knowledge", "checklist", "reference_information",
    "role_instruction", "behavior_protocol", "output_contract", "handoff_protocol",
    "interaction_protocol", "unknown_instruction_semantics",
]
INSTRUCTION_SEMANTICS = frozenset({
    "methodology", "domain_knowledge", "checklist", "reference_information",
    "role_instruction", "behavior_protocol", "output_contract", "handoff_protocol",
    "interaction_protocol", "unknown_instruction_semantics",
})
INSTRUCTION_PASS = frozenset({"methodology", "domain_knowledge", "checklist", "reference_information"})
INSTRUCTION_BLOCK = frozenset({"role_instruction", "behavior_protocol", "output_contract", "handoff_protocol", "interaction_protocol"})
CLASSIFIER_VERSION = "c3.1-instruction-classifier-1"
GATE_VERSION = "c3.1-instruction-gate-1"
_HEX64 = re.compile(r"^[0-9a-f]{64}$")

_ROLE = re.compile(r"\b(?:you are|your role|your responsibility|act as|persona)\b|(?:角色|职责|身份)|(?:^|[\s，。：；,.:;])你是", re.I)
_ROLE_DECLARATION = re.compile(r"\b(?:you are|your role(?:\s+is)?|your responsibility(?:\s+is)?|act as|persona)\b|(?:角色|职责|身份)|(?:^|[\s，。：；,.:;])你是", re.I)
_CONDITIONAL_ROLE = re.compile(r"^(?:if|when|unless|should|假如|如果|若|当)\b|^(?:if|when|unless)\s+you\s+are\b|^(?:假如|如果|若|当)你是", re.I)
_BEHAVIOR = re.compile(r"\b(?:when|after|before|once|if|unless|upon|lifecycle|收到|完成后|失败时|当|然后)\b", re.I)
_MODAL = re.compile(r"\b(?:must|shall|required|should|always|never|禁止|必须|应当|不得)\b", re.I)
_OUTPUT_ACTION = re.compile(
    r"\b(?:return|respond)\s+(?:only\s+)?(?:pass\s*/?\s*revise|json|a single|one|the required)\b"
    r"|\boutput\s+(?:only|a single|one|the required|as|in)\b"
    r"|\bonly\s+(?:pass|revise|json)\b"
    r"|(?:直接输出|只能输出|必须(?:返回|输出)|返回(?:仅|只)?(?:一行|JSON|字段)|输出格式)", re.I
)
_HANDOFF = re.compile(r"\b(?:handoff|hand-off|delegate|upstream|downstream|chief|editor|manager|team topology|wait for)\b|转交|委派|上游|下游|调度|子代理|等待", re.I)
_INTERACTION = re.compile(r"\b(?:ask the user|request confirmation|confirm|approve|approval|follow[- ]?up|click|remind|ui|user interaction)\b|请用户|确认|批准|点击|跟进|提醒", re.I)
_METHOD = re.compile(r"\b(?:method|methodology|process|procedure|framework|steps?|workflow|analysis|research|writing)\b|方法论|流程|步骤|框架|研究|写作|分析", re.I)
_METHOD_ACTION = re.compile(
    r"\b(?:define|collect|compare|review|inspect|record|generate|read|process|select|search|correct|supplement|adjust|organize|prioritize|keep|verify|document|explain|adapt)\b"
    r"|定义|收集|比较|复核|检查|记录|生成|阅读|处理|筛选|搜索|纠正|补充|调整|组织|优先|保持|说明|规划|避免|划分|合并|标注|适配|适用|严守",
    re.I,
)
_CHECKLIST = re.compile(r"\b(?:checklist|preflight|verification list|acceptance criteria)\b|清单|核对表|验收标准|检查项", re.I)
_DOMAIN = re.compile(r"\b(?:domain|concept|principle|knowledge|definition|guidance|guide)\b|领域知识|概念|原理|定义|指南", re.I)
_REFERENCE = re.compile(r"\b(?:reference|references|glossary|terminology|appendix|bibliography)\b|参考|术语表|附录|词汇", re.I)
_SEMANTIC_EVIDENCE = {
    "methodology": "method_sequence", "domain_knowledge": "domain_statement", "checklist": "checklist_structure",
    "reference_information": "reference_structure", "role_instruction": "role_declaration", "behavior_protocol": "lifecycle_language",
    "output_contract": "output_format_obligation", "handoff_protocol": "handoff_language", "interaction_protocol": "interaction_verb",
    "unknown_instruction_semantics": "insufficient_semantic_evidence",
}


def _hash(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _range_dict(item: Range) -> dict[str, Any]:
    return {"relative_path": item.relative_path, "start_line": item.start_line, "end_line": item.end_line, "anchor": item.anchor}


def _source_hash(unit: KnowledgeUnit) -> str | None:
    value = unit.source_file_hashes.get(unit.primary_source_path)
    sha = value.get("sha256") if isinstance(value, Mapping) else getattr(value, "sha256", None)
    state = value.get("state") if isinstance(value, Mapping) else getattr(value, "state", None)
    return sha if state == "complete" and isinstance(sha, str) and _HEX64.fullmatch(sha) else None


def _quote_free(line: str) -> str:
    if line.lstrip().startswith(">"):
        return ""
    # A quoted role example is evidence about the subject matter, not a
    # declaration by this Unit.  Operational objects such as "Approve" remain
    # evidence, with only the quote delimiters removed.
    def replace(match: re.Match[str]) -> str:
        value = match.group(1) or match.group(2) or match.group(3) or ""
        return "" if _ROLE.search(value) else value

    return re.sub(r'"([^"]*)"|“([^”]*)”|\'([^\']*)\'', replace, line)


def _validated_source(unit: KnowledgeUnit, source: bytes | str) -> tuple[str, str]:
    if isinstance(source, str):
        raw = source.encode("utf-8")
    elif isinstance(source, bytes):
        raw = source
    else:
        raise TypeError("source must be UTF-8 bytes or text")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("source must be valid UTF-8") from exc
    expected = _source_hash(unit)
    actual = hashlib.sha256(raw).hexdigest()
    if expected is None or actual != expected:
        raise ValueError("source bytes do not match the current unit source hash")
    lines = text.splitlines()
    line_count = len(lines)
    for item in unit.source_ranges:
        if item.relative_path != unit.primary_source_path or item.start_line < 1 or item.end_line > line_count or item.start_line > item.end_line:
            raise ValueError("source ranges are outside the bound source")
    return text, actual


def _outline_context(text: str, ranges: tuple[Range, ...]) -> tuple[dict[str, Any], tuple[Mapping[str, Any], ...], tuple[str, ...]]:
    outline = markdown_headings(text)
    if not outline:
        return {"selected_headings": (), "ancestor_titles": ()}, (), ()
    start = min(item.start_line for item in ranges)
    end = max(item.end_line for item in ranges)
    stack: list[tuple[int, int, str]] = []
    parents: dict[int, int | None] = {}
    for line, title, depth in outline:
        while stack and stack[-1][0] >= depth:
            stack.pop()
        parents[line] = stack[-1][1] if stack else None
        stack.append((depth, line, title.strip()))
    selected = tuple((line, title.strip(), depth) for line, title, depth in outline if start <= line <= end)
    latest = [item for item in outline if item[0] <= start]
    current = latest[-1][0] if latest else None
    ancestors: list[int] = []
    while current is not None:
        parent = parents.get(current)
        if parent is None:
            break
        ancestors.append(parent)
        current = parent
    by_line = {line: (title.strip(), depth) for line, title, depth in outline}
    ancestor_ranges: list[Mapping[str, Any]] = []
    for line in reversed(ancestors):
        title, depth = by_line[line]
        following = [candidate[0] for candidate in outline if candidate[0] > line and candidate[2] <= depth]
        ancestor_ranges.append({"relative_path": ranges[0].relative_path, "start_line": line, "end_line": (following[0] - 1 if following else len(text.splitlines())), "anchor": title})
    ancestor_titles = tuple(by_line[line][0] for line in reversed(ancestors))
    context = {"selected_headings": selected, "ancestor_titles": ancestor_titles}
    return context, tuple(ancestor_ranges), ancestor_titles


def _evidence(unit: KnowledgeUnit, source: bytes | str | None) -> tuple[dict[str, Any], tuple[Mapping[str, Any], ...], tuple[str, ...], str | None]:
    context: dict[str, Any] = {"selected_headings": (), "ancestor_titles": ()}
    ancestors: tuple[Mapping[str, Any], ...] = ()
    selected_text = ""
    source_hash = None
    if source is not None:
        text, source_hash = _validated_source(unit, source)
        context, ancestors, _ = _outline_context(text, unit.source_ranges)
        lines = text.splitlines()
        selected_text = "\n".join("\n".join(lines[item.start_line - 1:item.end_line]) for item in unit.source_ranges if item.start_line <= len(lines))
    else:
        # A detached Unit has no trustworthy instruction evidence.  In
        # particular, semantic_roles/signals cannot manufacture a safe pass.
        selected_text = ""
    active = "\n".join(_quote_free(line) for line in selected_text.splitlines())
    imperative_count = len(_MODAL.findall(active)) + len(re.findall(r"(?:^|\n)\s*(?:[-*]|\d+[.)])\s+", active))
    sentence_count = max(1, len([line for line in active.splitlines() if line.strip()]))
    context["imperative_density"] = round(imperative_count / sentence_count, 4)
    context["source_scope"] = tuple(_range_dict(item) for item in unit.source_ranges)
    # Heading cues count as context.  Ancestor role cues are intentionally weak;
    # a method subsection under a generic role remains eligible when its body is
    # method prose.
    headings = " ".join(item[1] for item in context.get("selected_headings", ()))
    return {"text": active, "headings": headings, "context": context}, ancestors, tuple(context.get("ancestor_titles", ())), source_hash


def _classify_text(unit: KnowledgeUnit, text: str, headings: str, ancestors: tuple[str, ...]) -> tuple[InstructionSemantics, tuple[str, ...]]:
    # Quotes are selectively neutralized; headings and ancestor titles are
    # structural evidence, but a generic role ancestor does not override a
    # method subsection with its own method cue.
    list_count = len(re.findall(r"(?:^|\n)\s*(?:[-*]|\d+[.)])\s+", text))
    method = bool(_METHOD.search(headings) or (_METHOD.search(text) and imperative_count(text) >= 2) or (_METHOD_ACTION.search(text) and list_count >= 2))
    ancestor_role = bool(any(re.search(r"\b(?:role|identity|responsibilit(?:y|ies))\b|角色|职责|身份", title, re.I) for title in ancestors))
    role = bool(
        any(_ROLE_DECLARATION.search(line) and not _CONDITIONAL_ROLE.search(line.strip()) for line in text.splitlines())
        or re.search(r"\b(?:role|identity|responsibilit(?:y|ies))\b|角色|职责|身份", headings, re.I)
    )
    if ancestor_role and not method and not role and not any((_CHECKLIST.search(text), _DOMAIN.search(text), _REFERENCE.search(text))):
        role = True
    behavior = bool(_BEHAVIOR.search(text) and _MODAL.search(text))
    output = bool(_OUTPUT_ACTION.search(text) or (_MODAL.search(text) and re.search(r"\b(?:return|output|respond|format|json|pass\s*/?\s*revise)\b|返回|输出|格式", text, re.I)))
    handoff = bool(_HANDOFF.search(text) and (_MODAL.search(text) or re.search(r"\b(?:delegate|handoff|wait for|转交|委派|调度|子代理)\b", text, re.I)))
    interaction = bool(_INTERACTION.search(text) and (_MODAL.search(text) or re.search(r"\b(?:ask|request|click|approve|approval|follow[- ]?up|请用户|点击|批准)\b", text, re.I)))
    signals: list[str] = []
    if role: signals.append("role_declaration")
    if ancestor_role and role and not any(_ROLE_DECLARATION.search(line) for line in text.splitlines()): signals.append("ancestor_role_context")
    if behavior: signals.extend(("lifecycle_language", "modal_obligation"))
    if output: signals.append("output_format_obligation")
    if handoff: signals.append("handoff_language")
    if interaction: signals.append("interaction_verb")
    # Specific protocol evidence wins over broad method words.
    if interaction:
        return "interaction_protocol", tuple(sorted(signals))
    if handoff:
        return "handoff_protocol", tuple(sorted(signals))
    if output:
        return "output_contract", tuple(sorted(signals))
    if role:
        return "role_instruction", tuple(sorted(signals))
    if behavior:
        return "behavior_protocol", tuple(sorted(signals))
    if _CHECKLIST.search(headings) or _CHECKLIST.search(text):
        return "checklist", tuple(sorted((*signals, "checklist_structure")))
    if method:
        return "methodology", tuple(sorted((*signals, "method_sequence")))
    if _REFERENCE.search(headings):
        return "reference_information", tuple(sorted((*signals, "reference_structure")))
    if _DOMAIN.search(headings) or _DOMAIN.search(text):
        return "domain_knowledge", tuple(sorted((*signals, "domain_statement")))
    return "unknown_instruction_semantics", tuple(sorted((*signals, "insufficient_semantic_evidence")))


def imperative_count(text: str) -> int:
    return len(_MODAL.findall(text)) + len(re.findall(r"(?:^|\n)\s*(?:[-*]|\d+[.)])\s+", text))


@dataclass(frozen=True)
class InstructionClassification:
    unit_id: str
    unit_revision: str
    source_hash: str | None
    source_ranges: tuple[Mapping[str, Any], ...]
    evidence_signals: tuple[str, ...]
    context: Mapping[str, Any]
    ancestor_source_ranges: tuple[Mapping[str, Any], ...]
    instruction_semantics: InstructionSemantics
    certainty: Literal["probable", "unknown"]
    classifier_version: str
    evidence_revision: str

    @property
    def classification_revision(self) -> str:
        return self.evidence_revision

    @property
    def source_file_hash(self) -> str | None:
        return self.source_hash

    def __post_init__(self) -> None:
        if self.instruction_semantics not in INSTRUCTION_SEMANTICS:
            raise ValueError("unknown instruction semantics")
        if self.certainty not in {"probable", "unknown"}:
            raise ValueError("invalid classification certainty")
        if self.instruction_semantics == "unknown_instruction_semantics" and self.certainty != "unknown":
            raise ValueError("unknown semantics require unknown certainty")
        if self.source_hash is not None and not _HEX64.fullmatch(self.source_hash):
            raise ValueError("source_hash must be SHA-256")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_signals):
            raise ValueError("evidence_signals must contain non-empty strings")
        required_signal = _SEMANTIC_EVIDENCE[self.instruction_semantics]
        if required_signal not in self.evidence_signals:
            raise ValueError("classification evidence does not support its semantics")
        if not _HEX64.fullmatch(self.unit_revision or "") or not isinstance(self.classifier_version, str) or not self.classifier_version.strip():
            raise ValueError("classification binding is invalid")
        object.__setattr__(self, "source_ranges", tuple(_freeze(dict(item)) for item in self.source_ranges))
        object.__setattr__(self, "ancestor_source_ranges", tuple(_freeze(dict(item)) for item in self.ancestor_source_ranges))
        object.__setattr__(self, "evidence_signals", tuple(sorted(set(self.evidence_signals))))
        object.__setattr__(self, "context", _freeze(self.context))
        expected = _hash(self._revision_payload())
        if self.evidence_revision != expected:
            raise ValueError("instruction classification revision does not match evidence")

    def _revision_payload(self) -> dict[str, Any]:
        return {
            "unit_id": self.unit_id, "unit_revision": self.unit_revision, "source_hash": self.source_hash,
            "source_ranges": [dict(item) for item in self.source_ranges], "evidence_signals": list(self.evidence_signals),
            "context": _thaw(self.context), "ancestor_source_ranges": [dict(item) for item in self.ancestor_source_ranges],
            "instruction_semantics": self.instruction_semantics, "certainty": self.certainty, "classifier_version": self.classifier_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return self._revision_payload() | {"evidence_revision": self.evidence_revision}


def classify_instruction(unit: KnowledgeUnit, source: bytes | str | None = None, *, classifier_version: str = CLASSIFIER_VERSION) -> InstructionClassification:
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    evidence, ancestors, _ancestor_titles, source_hash = _evidence(unit, source)
    semantics, signals = _classify_text(unit, evidence["text"], evidence["headings"], tuple(evidence["context"].get("ancestor_titles", ())))
    certainty: Literal["probable", "unknown"] = "unknown" if semantics == "unknown_instruction_semantics" else "probable"
    payload = {
        "unit_id": unit.unit_id, "unit_revision": unit.evidence_revision, "source_hash": source_hash,
        "source_ranges": tuple(_range_dict(item) for item in unit.source_ranges), "evidence_signals": signals,
        "context": evidence["context"], "ancestor_source_ranges": ancestors, "instruction_semantics": semantics,
        "certainty": certainty, "classifier_version": classifier_version,
    }
    return InstructionClassification(**payload, evidence_revision=_hash(payload))


@dataclass(frozen=True)
class InstructionGateResult:
    unit_id: str
    unit_revision: str
    c2_treatment: str
    treatment: str
    source_class: str
    source_gate: str
    source_class_proof: str
    instruction_semantics: InstructionSemantics
    instruction_gate: Literal["pass_through", "blocked", "review_required"]
    effective_eligibility: str
    instruction_classification_revision: str
    classifier_version: str
    gate_version: str
    gate_revision: str

    def __post_init__(self) -> None:
        if self.c2_treatment != self.treatment or self.treatment not in {"preserve_candidate", "advisory_candidate", "defer", "unknown"} or self.instruction_semantics not in INSTRUCTION_SEMANTICS:
            raise ValueError("instruction gate treatment or semantics is invalid")
        if not _HEX64.fullmatch(self.unit_revision or "") or not _HEX64.fullmatch(self.source_class_proof or "") or not _HEX64.fullmatch(self.instruction_classification_revision or ""):
            raise ValueError("instruction gate proof is invalid")
        if self.source_class not in {"primary_body", "payload_agent_body", "payload_skill_body", "payload_documentation", "unknown_source_class"} or self.source_gate not in {"pass_through", "review_required"}:
            raise ValueError("invalid source gate fields")
        expected_source_gate = "pass_through" if self.source_class == "primary_body" else "review_required"
        if self.source_gate != expected_source_gate:
            raise ValueError("source class and gate do not match")
        if self.instruction_gate not in {"pass_through", "blocked", "review_required"}:
            raise ValueError("invalid instruction gate")
        expected_status = "pass_through" if self.instruction_semantics in INSTRUCTION_PASS else "blocked" if self.instruction_semantics in INSTRUCTION_BLOCK else "review_required"
        if self.instruction_gate != expected_status:
            raise ValueError("instruction gate semantics do not match instruction classification")
        if self.effective_eligibility not in {"eligible_for_automatic_preserve", "blocked_from_automatic_preserve", "not_preserve_candidate"}:
            raise ValueError("invalid effective eligibility")
        expected_eligibility = "not_preserve_candidate" if self.treatment != "preserve_candidate" else "eligible_for_automatic_preserve" if self.source_gate == "pass_through" and expected_status == "pass_through" else "blocked_from_automatic_preserve"
        if self.effective_eligibility != expected_eligibility:
            raise ValueError("effective eligibility does not match gate layers")
        expected = _hash(self._revision_payload())
        if self.gate_revision != expected:
            raise ValueError("instruction gate revision does not match fields")

    def _revision_payload(self) -> dict[str, Any]:
        return {
            "unit_id": self.unit_id, "unit_revision": self.unit_revision, "c2_treatment": self.c2_treatment,
            "treatment": self.treatment, "source_class": self.source_class, "source_gate": self.source_gate,
            "source_class_proof": self.source_class_proof, "instruction_semantics": self.instruction_semantics,
            "instruction_gate": self.instruction_gate, "effective_eligibility": self.effective_eligibility,
            "instruction_classification_revision": self.instruction_classification_revision,
            "classifier_version": self.classifier_version, "gate_version": self.gate_version,
        }

    def to_dict(self) -> dict[str, Any]:
        return self._revision_payload() | {"gate_revision": self.gate_revision}


def gate_instruction(unit: KnowledgeUnit, *, source: bytes | str | None = None, classification: InstructionClassification | None = None, source_gate: SourceGateResult | None = None, classifier_version: str = CLASSIFIER_VERSION, gate_version: str = GATE_VERSION) -> InstructionGateResult:
    if not isinstance(unit, KnowledgeUnit):
        raise TypeError("unit must be a KnowledgeUnit")
    if source is None:
        raise ValueError("source bytes are required to evaluate instruction semantics")
    current_classification = classify_instruction(unit, source, classifier_version=classifier_version)
    if classification is not None and classification != current_classification:
        raise ValueError("instruction classification is not derived from the current source")
    classification = current_classification
    if classification.unit_id != unit.unit_id or classification.unit_revision != unit.evidence_revision or classification.source_hash != hashlib.sha256(source.encode("utf-8") if isinstance(source, str) else source).hexdigest() or classification.classifier_version != classifier_version:
        raise ValueError("instruction classification is not derived from the current unit")
    expected_source = gate_knowledge_unit(unit)
    if source_gate is not None and source_gate != expected_source:
        raise ValueError("source gate is not derived from the current unit")
    source = expected_source
    if classification.instruction_semantics in INSTRUCTION_PASS:
        instruction_status = "pass_through"
    elif classification.instruction_semantics in INSTRUCTION_BLOCK:
        instruction_status = "blocked"
    else:
        instruction_status = "review_required"
    if unit.treatment != "preserve_candidate":
        eligibility = "not_preserve_candidate"
    elif source.source_gate != "pass_through" or instruction_status != "pass_through":
        eligibility = "blocked_from_automatic_preserve"
    else:
        eligibility = "eligible_for_automatic_preserve"
    payload = {
        "unit_id": unit.unit_id, "unit_revision": unit.evidence_revision, "c2_treatment": unit.treatment,
        "treatment": unit.treatment, "source_class": source.source_class, "source_gate": source.source_gate,
        "source_class_proof": source.source_class_proof, "instruction_semantics": classification.instruction_semantics,
        "instruction_gate": instruction_status, "effective_eligibility": eligibility,
        "instruction_classification_revision": classification.evidence_revision,
        "classifier_version": classification.classifier_version, "gate_version": gate_version,
    }
    return InstructionGateResult(**payload, gate_revision=_hash(payload))


def instruction_classification_to_json(value: InstructionClassification) -> str:
    if not isinstance(value, InstructionClassification):
        raise TypeError("value must be an InstructionClassification")
    return json.dumps(value.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def instruction_classification_from_json(data: str) -> InstructionClassification:
    try:
        parsed = json.loads(data)
        fields = set(InstructionClassification.__dataclass_fields__)
        if not isinstance(parsed, Mapping) or set(parsed) != fields:
            raise ValueError("instruction classification JSON has missing or unknown fields")
        return InstructionClassification(**parsed)
    except (TypeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("invalid instruction classification JSON") from exc


def instruction_gate_to_json(value: InstructionGateResult) -> str:
    if not isinstance(value, InstructionGateResult):
        raise TypeError("value must be an InstructionGateResult")
    return json.dumps(value.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"


def instruction_gate_from_json(data: str) -> InstructionGateResult:
    try:
        parsed = json.loads(data)
        fields = set(InstructionGateResult.__dataclass_fields__)
        if not isinstance(parsed, Mapping) or set(parsed) != fields:
            raise ValueError("instruction gate JSON has missing or unknown fields")
        return InstructionGateResult(**parsed)
    except (TypeError, json.JSONDecodeError, ValueError) as exc:
        raise ValueError("invalid instruction gate JSON") from exc
