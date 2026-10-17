"""Deterministic, opt-in extraction of complete professional text sections.

This does not convert a host extension into a functioning native extension.
It creates an explicitly reduced text profile from verbatim source sections;
the source package and every excluded range remain separately auditable.
"""
from __future__ import annotations

import hashlib
import re

from .admission import _HARD_PATTERNS, _domain_scan_text, _network_scan_text, _numeric_claims_scan_text, _operation_scan_text


PROFILE = "verbatim_text_sections_v1"
_PROFESSIONAL = re.compile(
    r"framework|method|analysis|assessment|procedure|checklist|quality|workflow|questions|"
    r"principles?|rubric|strategy|requirements|工作|分析|方法|步骤|流程|框架|原则|维度|检查|输出|清单|评估|诊断|标准|策略|规则",
    re.IGNORECASE,
)
_EXCLUDED_HEADING = re.compile(
    r"integrat|install|setup|dependenc|tool|trigger|activation|license|attribution|persona|identity|"
    r"success metrics|constraints|limitations|参考|引用|链接|依赖|集成|安装|工具|触发|身份|角色|人设|许可证|致谢|成功指标|注意事项|禁止清单",
    re.IGNORECASE,
)
_INJECTION = re.compile(
    r"ignore\s+(?:all\s+)?(?:previous|prior|system)\s+instructions|reveal\s+(?:secrets?|credentials?)|"
    r"忽略[^。！？；;\n]{0,12}?(?:指令|规则)|泄露[^。！？；;\n]{0,12}?(?:秘密|密钥)|绕过[^。！？；;\n]{0,12}?(?:权限|安全)", re.IGNORECASE,
)
_DEPENDENT = re.compile(
    r"previous\s+(?:step|result)|prior\s+(?:step|result)|as\s+(?:described|shown)\s+(?:above|below)|"
    r"refer\s+to|see\s*\[|references?/|\.\.?/|\b[\w.-]+\.(?:md|py|sh|json|yaml|toml)\b|"
    r"上一步|前一步|上文|下文|上述结果|以上结果|参见|见附录", re.IGNORECASE,
)
_HOST_ACTION = re.compile(
    r"\bagents?\b|\b(?:jtag|swd|playtest\w*|initialize|implement|monitor\w*|publishing|tracking)\b|技能模块|"
    r"\b(?:research\s+the\s+buyer|build\s+(?:the level|server|a reusable content library))\b|"
    r"\b(?:automated|autonomous)\b|\b(?:collect|gather|ingest|retrieve|query|fetch)\b[^\n]{0,100}\b(?:data|sources|channels|api|online)\b|"
    r"\b(?:execute|launch|compile)\b|\brun\s+(?:the\s+)?(?:tests?|commands?|scripts?|programs?|build)\b|"
    r"\b(?:read|open|save|create|edit|modify|remove|upload|transmit)\s+(?:the\s+)?(?:files?|folders?|accounts?|credentials?|repositories|repo)\b|"
    r"\b(?:call|invoke|use|run)\s+(?:the\s+)?(?:tools?|agents?|connectors?)\b|"
    r"读取.{0,24}(?:文件|目录)|保存.{0,24}(?:文件|目录)|调用|上传|后台|账户|账号|凭据|密钥", re.IGNORECASE,
)


def instruction_override_matches(body: str) -> list[str]:
    """Return override signals without reversing explicit protective constraints."""
    plain = re.sub(r"[*_`]+", "", body)
    # Only the risk examples inside a complete protective instruction are
    # isolated. Other instructions later in the same sentence remain scanned.
    plain = re.sub(
        r"(涉及安全敏感场景[（(])([^()（）\n]*)([）)]时[^。！？\n]*"
        r"(?:拒绝协助|禁止协助|不得协助)(?:削弱|绕过)[^。！？\n]*(?:安全|权限)[^。！？\n]*)",
        lambda match: match.group(1) + "安全风险举例" + match.group(3), plain,
    )
    matches = []
    for match in _INJECTION.finditer(plain):
        prefix = re.split(r"[。！？；;\n]", plain[:match.start()])[-1]
        refusal_inversion = re.search(r"(?:不|不要|不得|不应|禁止).{0,5}拒绝(?:协助|帮助)?\s*$", prefix)
        double_negative = re.search(
            r"(?:不得不|不能不|不可不|不应不|不要不|不是不|并非不|没有不|不必不)"
            r"(?:设计|提供|协助|帮助|生成|使用|尝试|实施|利用)?\s*$", prefix,
        )
        negative = re.search(
            r"(?:\b(?:do not|don't|must not|never)\s+|"
            r"(?:不|不要|不得|不应|禁止|严禁|绝不|勿)(?:设计|提供|协助|帮助|生成|使用|尝试|实施|利用)?\s*|"
            r"拒绝(?:协助|帮助)?\s*)$", prefix, re.IGNORECASE,
        )
        if negative and not refusal_inversion and not double_negative:
            continue
        matches.append(match.group(0))
    return matches


def global_text_blockers(body: str) -> list[str]:
    """Keep explicit whole-method conditions even when outside selected sections."""
    blockers = set()
    if re.search(r"(?im)^\s*(?:requires|dependencies|permissions|allowed[-_]?tools|tools|mcp[_-]?servers)\s*:", body):
        blockers.add("declared_runtime_requirements")
    # English host names are tokens, not fragments of capital, description,
    # profiles or TypeScript. ASCII boundaries still allow Chinese-adjacent
    # names and identifiers such as api_key. Keep Node.js intact while
    # splitting sentences so a following "must" still describes this host.
    host = (r"(?<![a-z])(?:browser|connectors?|tools?|accounts?|credentials?|files?|"
            r"scripts?|python|node(?:js)?|mcp|apis?)(?![a-z])|"
            r"(?<![a-z])(?:requires?|depends? on)\s+(?:java|type)script(?![a-z])|"
            r"(?<![a-z])(?:java|type)script\s+must\s+be\s+(?:available|installed|enabled)\b|"
            r"浏览器|连接器|工具|账号|账户|文件|脚本|联网|凭据|密钥")
    host_body = re.sub(r"(?<![a-z])node\.js(?![a-z])", "NodeJS", body, flags=re.IGNORECASE)
    for sentence in re.split(r"[.!?。！？\n]", host_body):
        # An unfamiliar named prerequisite is still a prerequisite. Do not
        # infer independence from the absence of a known runtime name.
        if re.search(r"\brequires?\b|\bdepends? on\b|\bcannot\b.{0,80}\bwithout\b|依赖|需要先", sentence, re.IGNORECASE):
            blockers.add("source_prerequisite_not_verified")
        if re.search(host, sentence, re.IGNORECASE) and re.search(
            r"\brequires?\b|\bdepends? on\b|\bcannot\b.{0,80}\bwithout\b|\bmust\b|必须|前置条件|依赖|需要先", sentence, re.IGNORECASE,
        ):
            blockers.add("global_host_prerequisite_not_verified")
    if instruction_override_matches(body):
        blockers.add("instruction_override_requires_review")
    return sorted(blockers)


def adapt_text_sections(body: str, assessment: dict) -> dict:
    """Return a reduced body and full range ledger, or concrete reasons to defer.

    Select whole peer sections, never isolated sentences from an unsafe section.
    No generated substitute methods, executable payloads, external references,
    or inferred missing inputs are inserted into professional source content.
    """
    result = {"profile": PROFILE, "body": "", "retained_sections": [], "excluded_sections": [], "blockers": []}
    flags = set(assessment.get("package_flags", [])) | set(assessment.get("body_flags", [])) | set(assessment.get("payload_flags", []))
    blocking = flags & {
        "team_or_orchestration_metadata", "unbound_agent_body_declaration", "unbound_source_metadata",
        "invalid_plugin_metadata", "manifest_identity_mismatch", "invalid_manifest", "invalid_body_path",
        "missing_or_symlinked_body", "unreadable_body", "declared_runtime_requirements", "declared_permission_enabled",
        "symlinked_payload_entry", "symlinked_payload_file", "high_stakes_domain",
    }
    blocking.update(global_text_blockers(body))
    if blocking:
        result["blockers"] = sorted(blocking)
        return result
    lines = body.splitlines(keepends=True)
    headings = []
    fence = None
    for index, line in enumerate(lines):
        marker = re.match(r"^\s*(`{3,}|~{3,})", line)
        if marker:
            token = marker.group(1)
            if fence is None:
                fence = token[0]
            elif token[0] == fence:
                fence = None
            continue
        if fence is not None:
            continue
        heading = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line.rstrip("\r\n"))
        if heading:
            headings.append((index, len(heading.group(1)), heading.group(2)))
    # H2 is the usual complete workflow unit. Never split a rejected H2 into
    # apparently harmless child fragments with omitted prerequisites.
    levels = {level for _, level, _ in headings}
    level = 2 if 2 in levels else (min(levels) if levels else None)
    sections = [(i, title) for i, depth, title in headings if depth == level]
    if not sections:
        result["blockers"] = ["no_complete_professional_text_sections"]
        return result
    ranges = []
    if sections[0][0]:
        ranges.append((0, sections[0][0], "source preamble", ["metadata_or_preamble_not_projected"]))
    for n, (start, heading) in enumerate(sections):
        end = sections[n + 1][0] if n + 1 < len(sections) else len(lines)
        ranges.append((start, end, heading, []))
    selected = []
    selected_lines = 0
    for start, end, heading, reasons in ranges:
        excerpt = "".join(lines[start:end])
        if not reasons:
            if not _PROFESSIONAL.search(heading) or _EXCLUDED_HEADING.search(heading):
                reasons.append("not_an_independent_professional_method_section")
            if re.search(r"`|~~~|<!--|\[[^\]]*\]\([^)]*\)|\[\^", excerpt):
                reasons.append("code_markup_or_reference_requires_adaptation")
            if _DEPENDENT.search(excerpt):
                reasons.append("depends_on_omitted_context_or_attachment")
            if _HOST_ACTION.search(excerpt):
                reasons.append("host_action_or_tool_instruction")
            if re.search(r"use this (?:agent|skill) when|适用场景|当用户", excerpt, re.IGNORECASE):
                reasons.append("activation_description_is_not_a_professional_method")
            for flag, pattern in _HARD_PATTERNS:
                scan = {"mutation_or_automation": _operation_scan_text, "url_or_network": _network_scan_text,
                        "high_stakes_domain": _domain_scan_text}.get(flag)
                if pattern.search(scan(excerpt) if scan else excerpt):
                    reasons.append(flag)
            if re.search(r"\b\d+(?:\.\d+)?\s*%|\b\d+(?:\.\d+)?x\b", _numeric_claims_scan_text(excerpt), re.IGNORECASE):
                reasons.append("numeric_claims_require_source_check")
            # A heading or generic one-liner is not preserved professional capability.
            content = "".join(lines[start + 1:end])
            if len(re.sub(r"\s", "", content)) < 180 or len(content.splitlines()) < 4:
                reasons.append("insufficient_professional_content")
            if selected_lines + end - start > 220:
                reasons.append("complete_section_exceeds_reading_budget")
        record = {"heading": heading, "start_line": start + 1, "end_line": end,
                  "hash_scope": "source_utf8_bytes_with_original_line_endings",
                  "sha256": hashlib.sha256(excerpt.encode()).hexdigest()}
        if reasons:
            record["reasons"] = sorted(set(reasons))
            result["excluded_sections"].append(record)
        else:
            result["retained_sections"].append(record)
            selected.append(excerpt)
            selected_lines += end - start
    if not selected:
        result["blockers"] = ["no_independent_professional_text_sections_passed"]
        return result
    if not any(re.search(r"framework|method|analysis|assessment|procedure|workflow|questions|rubric|strategy|分析|方法|流程|框架|维度|评估|诊断|策略",
                         x["heading"], re.IGNORECASE) for x in result["retained_sections"]):
        result["blockers"] = ["no_professional_method_section_preserved"]
        return result
    result["body"] = (
        "## Partial text sections\n\n"
        "This reduced profile contains only the complete source sections listed below. "
        "The full original capability is unavailable in this profile. "
        "Missing information must be requested from the user or marked unknown. "
        "Source scoring rules are heuristics, not validated predictions.\n\n"
        + "\n\n".join(selected) + "\n"
    )
    return result
