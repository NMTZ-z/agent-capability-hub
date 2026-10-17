#!/usr/bin/env python3
"""Read-only cohort admission screening for imported ACH assets.

This report is a static fast-lane filter, not a security or quality approval.
It never executes a payload, installs dependencies, changes catalog state, or
rewrites staging. A later, explicitly authorized normalization step may use
the eligible rows as a review cohort.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import tomllib
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


DIRECTORY_TYPES = {
    "workflows": "workflow",
    "experts": "expert",
    "skills": "skill",
    "recipes": "recipe",
}

_TEXT_SUFFIXES = {
    ".c",
    ".cc",
    ".cjs",
    ".cpp",
    ".h",
    ".hpp",
    ".ini",
    ".js",
    ".json",
    ".md",
    ".ps1",
    ".py",
    ".rs",
    ".sh",
    ".sql",
    ".toml",
    ".ts",
    ".txt",
    ".yaml",
    ".yml",
}
_IMAGE_SUFFIXES = {".gif", ".jpeg", ".jpg", ".png", ".svg", ".webp"}


def _operation_scan_text(text: str) -> str:
    """Disambiguate narrow editorial phrases; retain all other action signals.

    This affects classification only. The admitted body remains unchanged.
    A draft suitable for publication and a list of removed words do not ask
    the Agent to operate an account or delete a filesystem object.
    """
    if re.search(r"发布[^。！？\n]{0,60}(?:到|账号|账户|后台|接口)", text):
        return text
    text = re.sub(r"删除了哪些(?:词|短语|句子)", "文本编辑说明", text)
    for phrase in (
        "生成可直接发布的原生内容", "输出可直接发布的原生内容", "输出完整可发布稿件",
        "和可发布稿件", "确认发布平台", "时长与发布平台", "附带发布提示", "配图建议与发布提示",
    ):
        text = text.replace(phrase, phrase.replace("发布", "交付稿件"))
    text = text.replace("不确定时", "有疑问时").replace("结构清晰可执行", "结构清晰可理解")
    text = re.sub(r"向专家发送(?=需要润色的文字)", "提供给专家", text)
    text = re.sub(r"\bpublish-ready\b", "draft-ready", text, flags=re.IGNORECASE)
    # Only complete, known human-editor reminders are editorial context.
    # A confirmation followed by an Agent action must retain its action flag.
    text = re.sub(
        r"生成后请用户复核(?:事实|营销话术、引用来源与平台违禁词|事实准确性、广告话术与引用来源)再发布[。.]",
        "稿件交付后由用户自行复核处理。", text,
    )
    return text


def _token_scan_text(text: str) -> str:
    """Design systems and model usage units are not authentication tokens."""
    return re.sub(
        r"\b(?:design\s+(?:tokens\b|token\s+systems?\b)|"
        r"tokens?\s+(?:weighting|budgets?|counts?|usage|consumption|costs?)\b)|"
        r"\btokens?\s*(?:预算|成本|消耗|使用效率|使用量|数量)",
        "technical-unit", text, flags=re.IGNORECASE,
    )


def _network_scan_text(text: str) -> str:
    """Technology nouns do not require a browser invocation or network grant."""
    text = _token_scan_text(text)
    if re.search(
        r"\b(?:use|access|open|launch|run|connect|retrieve|get|call|navigate|fetch|query|read|write|send|download|export|execute|obtain|collect|pull|scrape|search|request|visit)\b"
        r"|调用|访问|打开|抓取|取数|检索|采集", text, re.IGNORECASE,
    ):
        return text
    return re.sub(r"\bbrowser(?:-based| APIs| limitations)\b", "web technology", text, flags=re.IGNORECASE)


def _domain_scan_text(text: str) -> str:
    """Software naming/version qualifiers do not refer to a minor person."""
    return re.sub(
        r"\bminor\s+(?:naming\s+(?:improvements?|changes?|issues?)|versions?)\b",
        "software-detail", text, flags=re.IGNORECASE,
    )


def _numeric_claims_scan_text(text: str) -> str:
    """Disambiguate CSS layout units inside CSS fences, preserving prose claims."""
    lines = text.splitlines(keepends=True)
    fence = None
    css = False
    css_comment = False
    result = []
    layout = re.compile(
        r"^(\s*(?:(?:min-|max-)?(?:width|height)|left|right|top|bottom|"
        r"margin(?:-(?:left|right|top|bottom))?|padding(?:-(?:left|right|top|bottom))?|"
        r"transform|translate|flex-basis|border-radius)\s*:\s*)([^;{}\n]*)(;?)", re.IGNORECASE,
    )
    for line in lines:
        marker = re.match(r"^\s*(`{3,}|~{3,})([^\r\n]*)", line)
        if marker:
            token = marker.group(1)
            if fence is None:
                fence = token
                css = marker.group(2).strip().lower() == "css"
                css_comment = False
            elif token[0] == fence[0] and len(token) >= len(fence) and not marker.group(2).strip():
                fence, css, css_comment = None, False, False
        elif css:
            match = layout.match(line) if not css_comment else None
            if match:
                value, separator, comment = match.group(2).partition("/*")
                value = re.sub(r"[-+]?\d+(?:\.\d+)?%", "css-length", value)
                line = match.group(1) + value + separator + comment + match.group(3) + line[match.end():]
            for marker in re.finditer(r"/\*|\*/", line):
                if marker.group(0) == "/*":
                    css_comment = True
                else:
                    css_comment = False
        result.append(line)
    return "".join(result)


_CONDITION_SIGNALS = {
    "declared_runtime_requirements", "nested_skill_or_dependency",
    "global_host_prerequisite_not_verified", "source_prerequisite_not_verified",
}


def classify_review_signals(flags: Iterable[str]) -> dict[str, list[str]]:
    """Separate conditions from content signals; neither proves a vulnerability."""
    values = set(flags) - {"payload_present"}
    return {"condition_flags": sorted(values & _CONDITION_SIGNALS),
            "content_review_signals": sorted(values - _CONDITION_SIGNALS)}

# These patterns intentionally err on the side of deferral. A false positive
# costs a later manual review; a false negative could turn an imported
# extension into a formal default capability.
_HARD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "url_or_network",
        re.compile(
            r"https?://|www\.|\b(?:web[_ -]?search|browser|playwright|selenium|fetch\(|requests\.)\b"
            r"|\b(?:mcp|api[ _-]?key|api_key|credentials?|password|token|download|provider|ffmpeg|tui)\b"
            r"|\b(?:tenor|giphy)\b|联网|网络搜索|浏览器|外部系统|检索市场|下载",
            re.IGNORECASE,
        ),
    ),
    (
        "command_or_code_execution",
        re.compile(
            r"```(?:bash|sh|shell|powershell|python|javascript|typescript|js|ts|json|yaml|toml|c|cpp|sql)\b"
            r"|(?:^|\s)(?:curl|wget|npm|pip|python|node|bash|powershell|chmod|sudo|git|songsee|gifgrep)\b"
            r"|(?:^|[\s/])scripts?/|\bpackage\.json\b|\bsetup\.(?:sh|ps1|bat)\b|命令行|执行代码",
            re.IGNORECASE | re.MULTILINE,
        ),
    ),
    (
        "mutation_or_automation",
        re.compile(
            r"\b(?:install|execute|publish|send|outreach|deploy|delete|schedule|automation|reminder|streak|progress|archive)\b"
            r"|\bstore(?:d)? locally\b|\bwrite\s+(?:file|files|data|to|into|config|memory|notes)\b"
            r"|\btrack\s+(?:habits?|progress|completions?|history|data)\b"
            r"|安装|执行|发布|发送|外联|部署|删除|写入|定时|自动化|编排|落库|自动调用|联系客户|提醒|打卡|连续记录|进度|历史记录",
            re.IGNORECASE,
        ),
    ),
    (
        "nested_skill_or_orchestration",
        re.compile(
            r"\b(?:agent[ -]?team|sendmessage|sub[- ]?agents?|orchestrat\w*)\b"
            r"|\b(?:call|invoke|load|activate|run|use)\s+(?!(?:this|current)\b)"
            r"(?:the\s+)?(?:[`\w.-]+\s+){0,4}skills?\b"
            r"|\b(?:requires?|depends on)\b[^\n]{0,64}\bskills?\b"
            r"|(?:^|/)skills?/|子\s*skill|内置\s*Skill|自动编排"
            r"|(?:调用|加载|运行)\s*(?!(?:此|本|该|当前)\s*(?:skill|技能))[^。！？\n]{0,48}(?:skill|技能)",
            re.IGNORECASE,
        ),
    ),
    (
        "high_stakes_domain",
        re.compile(
            r"\b(?:investment advice|financial advice|medical advice|legal advice|self[- ]?harm|suicide|minor)\b"
            r"|投资建议|财务建议|税务|法律意见|医疗建议|自伤|自杀|未成年人|家暴|性侵|精神障碍",
            re.IGNORECASE,
        ),
    ),
    (
        "persistent_or_sensitive_state",
        re.compile(
            r"\b(?:database|crm|gmail|slack|persistent state|stored locally|save(?:d)? memory)\b"
            r"|记忆画像|画像|数据库|知识库|本地存储|持久化",
            re.IGNORECASE,
        ),
    ),
)

_GROUP_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("software", ("software", "developer", "firmware", "unreal", "coding", "program", "编程", "开发")),
    ("design", ("design", "visual", "ui", "ux", "设计", "视觉")),
    ("writing", ("writing", "writer", "content", "copy", "文案", "写作", "内容")),
    ("marketing", ("marketing", "growth", "commerce", "social", "营销", "增长", "电商")),
    ("research", ("research", "analysis", "研究", "分析")),
    ("productivity", ("productivity", "workflow", "assistant", "效率", "流程")),
    ("education", ("education", "learning", "teacher", "教育", "学习")),
)


@dataclass(frozen=True)
class Admission:
    capability_id: str
    capability_type: str
    source_path: str
    group: str
    decision: str
    body_sha256: str | None
    body_lines: int
    payload_file_count: int
    payload_files: tuple[str, ...]
    package_flags: tuple[str, ...]
    body_flags: tuple[str, ...]
    payload_flags: tuple[str, ...]
    package_decision: str
    body_treatment: str
    overall_decision: str
    hard_flags: tuple[str, ...]
    soft_flags: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            **classify_review_signals(self.package_flags + self.body_flags + self.payload_flags),
            "capability": f"{self.capability_type}:{self.capability_id}",
            "capability_id": self.capability_id,
            "capability_type": self.capability_type,
            "source_path": self.source_path,
            "group": self.group,
            "decision": self.decision,
            "body_sha256": self.body_sha256,
            "body_lines": self.body_lines,
            "payload_file_count": self.payload_file_count,
            "payload_files": list(self.payload_files),
            "package_flags": list(self.package_flags),
            "body_flags": list(self.body_flags),
            "payload_flags": list(self.payload_flags),
            "package_decision": self.package_decision,
            "body_treatment": self.body_treatment,
            "overall_decision": self.overall_decision,
            "hard_flags": list(self.hard_flags),
            "soft_flags": list(self.soft_flags),
        }


def assess_repository(
    root: Path,
    *,
    source_tree: str = "staging",
    capability_type: str | None = None,
) -> dict[str, Any]:
    """Assess imported assets without executing or mutating them."""

    root = root.resolve()
    assessments: list[Admission] = []
    formal_keys = _formal_keys(root)
    duplicates_skipped = 0
    tree = root / source_tree
    for plural, asset_type in DIRECTORY_TYPES.items():
        if capability_type and capability_type != asset_type:
            continue
        type_root = tree / plural
        if not type_root.is_dir():
            continue
        for asset_dir in sorted(type_root.iterdir(), key=lambda path: path.name):
            if asset_dir.is_dir() and not asset_dir.is_symlink():
                if (asset_type, asset_dir.name) in formal_keys:
                    duplicates_skipped += 1
                    continue
                assessments.append(_assess_asset(root, asset_dir, asset_type))

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for assessment in assessments:
        groups[assessment.group].append(assessment.to_dict())
    decisions = Counter(item.decision for item in assessments)
    overall_decisions = Counter(item.overall_decision for item in assessments)
    return {
        "schema_version": 2,
        "evidence_kind": "static_batch_admission_screen_not_security_or_quality_approval",
        "root": str(root),
        "source_tree": source_tree,
        "policy": {
            "eligible_action": "manual_or_explicitly_authorized_formal_candidate_review_only",
            "default_status": "candidate",
            "excluded_actions": ["execute", "install", "promote_to_pilot", "promote_to_enabled", "rewrite_staging"],
            "hard_gate_is_conservative": True,
            "preserve_candidate_is_approval": False,
        },
        "summary": {
            "assets": len(assessments),
            "duplicates_skipped": duplicates_skipped,
            "eligible_for_candidate_review": decisions["eligible"],
            "deferred": decisions["defer"],
            "preserve_candidates": overall_decisions["preserve_candidate"],
            "advisory_reviews": overall_decisions["advisory_review"],
            "overall_deferred": overall_decisions["defer"],
            "groups": len(groups),
        },
        "groups": {
            group: {
                "count": len(items),
                "eligible": sum(item["decision"] == "eligible" for item in items),
                "deferred": sum(item["decision"] == "defer" for item in items),
                "preserve_candidates": sum(item["overall_decision"] == "preserve_candidate" for item in items),
                "advisory_reviews": sum(item["overall_decision"] == "advisory_review" for item in items),
                "overall_deferred": sum(item["overall_decision"] == "defer" for item in items),
                "items": items,
            }
            for group, items in sorted(groups.items())
        },
        "assets": [item.to_dict() for item in sorted(assessments, key=lambda item: (item.group, item.capability_type, item.capability_id))],
    }


def _formal_keys(root: Path) -> set[tuple[str, str]]:
    """Find formal IDs so a staging duplicate is never proposed again."""

    keys: set[tuple[str, str]] = set()
    library = root / "library"
    for plural, asset_type in DIRECTORY_TYPES.items():
        type_root = library / plural
        if not type_root.is_dir():
            continue
        for asset_dir in type_root.iterdir():
            manifest_path = asset_dir / "manifest.toml"
            if not asset_dir.is_dir() or asset_dir.is_symlink() or not manifest_path.is_file():
                continue
            try:
                manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
                continue
            if isinstance(manifest, dict) and manifest.get("id") == asset_dir.name:
                keys.add((asset_type, asset_dir.name))
    return keys


def _assess_asset(root: Path, asset_dir: Path, asset_type: str) -> Admission:
    capability_id = asset_dir.name
    source_path = asset_dir.relative_to(root).as_posix()
    package_flags: set[str] = set()
    body_flags: set[str] = set()
    payload_flags: set[str] = set()
    soft_flags: set[str] = set()
    manifest: dict[str, Any] = {}
    body_text = ""
    body_sha256: str | None = None
    body_lines = 0

    manifest_path = asset_dir / "manifest.toml"
    if not manifest_path.is_file() or manifest_path.is_symlink():
        package_flags.add("missing_or_symlinked_manifest")
    else:
        try:
            raw = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
            manifest = raw if isinstance(raw, dict) else {}
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            package_flags.add("invalid_manifest")

    if manifest.get("id") != capability_id or manifest.get("type") != asset_type:
        package_flags.add("manifest_identity_mismatch")
    body_name = manifest.get("body")
    if not isinstance(body_name, str) or Path(body_name).is_absolute() or ".." in Path(body_name).parts:
        package_flags.add("invalid_body_path")
    else:
        body_path = asset_dir / body_name
        if not body_path.is_file() or _has_symlink_component(body_path, asset_dir):
            package_flags.add("missing_or_symlinked_body")
        else:
            try:
                body_text = body_path.read_text(encoding="utf-8")
                body_sha256 = hashlib.sha256(body_text.encode()).hexdigest()
                body_lines = len(body_text.splitlines())
            except (OSError, UnicodeDecodeError):
                package_flags.add("unreadable_body")

    payload_root = asset_dir / "payload"
    payload_entries: list[Path] = []
    if payload_root.is_symlink():
        payload_flags.add("symlinked_payload_entry")
    elif payload_root.is_dir():
        payload_entries = list(payload_root.rglob("*"))
        if any(path.is_symlink() for path in payload_entries):
            payload_flags.add("symlinked_payload_entry")
    elif payload_root.exists():
        payload_flags.add("invalid_payload_root")
    payload_files = sorted(
        (path for path in payload_entries if path.is_file() and not path.is_symlink()),
        key=lambda path: path.relative_to(asset_dir).as_posix(),
    )
    payload_file_count = len(payload_files)
    provenance = manifest.get("import_provenance", {})
    metadata_wrapper = ""
    if isinstance(provenance, dict) and "source_metadata_path" in provenance:
        wrapper = asset_dir / "payload" / "SKILL.md"
        if (provenance.get("source_metadata_path") == "SKILL.md"
            and provenance.get("source_body_path") == "SKILLS.md"
            and wrapper.is_file() and not _has_symlink_component(wrapper, asset_dir)
            and hashlib.sha256(wrapper.read_bytes()).hexdigest() == provenance.get("source_metadata_sha256")
            and body_sha256 is not None
            and hashlib.sha256(body_path.read_bytes()).hexdigest() == provenance.get("source_body_sha256")):
            try:
                metadata_wrapper = wrapper.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                package_flags.add("unbound_source_metadata")
        else:
            package_flags.add("unbound_source_metadata")
        if metadata_wrapper and re.search(
            r"(?im)^\s*(?:requires|dependencies|permissions|allowed[-_]?tools|tools|mcp[_-]?servers)\s*:",
            metadata_wrapper,
        ):
            package_flags.add("declared_runtime_requirements")
    if payload_file_count:
        payload_flags.add("payload_present")
    if payload_file_count > 5:
        payload_flags.add("payload_too_large")
    for path in payload_files:
        if path.is_symlink():
            payload_flags.add("symlinked_payload_file")
            continue
        relative = path.relative_to(asset_dir).as_posix()
        is_metadata_wrapper = bool(metadata_wrapper) and relative == "payload/SKILL.md"
        if not _allowed_payload_file(path, asset_dir) and not is_metadata_wrapper:
            payload_flags.add("payload_contains_unapproved_files")
        if not is_metadata_wrapper and ("/skills/" in f"/{relative}" or relative.endswith("/SKILL.md")):
            payload_flags.add("nested_skill_or_dependency")
        if "/agents/" in f"/{relative}":
            payload_flags.add("nested_agent_or_orchestration")

    plugin = _read_plugin(asset_dir)
    if plugin is None and (asset_dir / "payload" / ".codebuddy-plugin" / "plugin.json").is_file():
        package_flags.add("invalid_plugin_metadata")
    elif plugin:
        if any(plugin.get(key) for key in ("requires", "dependencies", "mcpServers", "mcp_servers", "tools")):
            package_flags.add("declared_runtime_requirements")
        declared_skills = plugin.get("skills")
        if isinstance(declared_skills, list) and declared_skills:
            package_flags.add("nested_skill_or_dependency")
        agents = plugin.get("agents")
        provenance = manifest.get("import_provenance", {})
        agent_name = plugin.get("agentName")
        ordinary_single_agent = (
            plugin.get("expertType") == "agent"
            and isinstance(agent_name, str)
            and bool(agent_name)
            and not any(char in agent_name for char in ("/", "\\", "\0"))
            and isinstance(agents, list)
            and agents == [f"./agents/{agent_name}.md"]
            and "teamInfo" not in plugin
            and isinstance(provenance, dict)
            and provenance.get("source_body_path") == f"agents/{agent_name}.md"
            and body_sha256 is not None
            and provenance.get("source_body_sha256") == hashlib.sha256(body_path.read_bytes()).hexdigest()
        )
        if plugin.get("expertType") == "team" or "teamInfo" in plugin or (
            isinstance(agents, list) and len(agents) > 1
        ):
            package_flags.add("team_or_orchestration_metadata")
        elif "agents" in plugin and not ordinary_single_agent:
            package_flags.add("unbound_agent_body_declaration")
        if plugin.get("expertType") == "agent":
            soft_flags.add("source_agent_metadata_stripped")

    permissions = manifest.get("permissions")
    if isinstance(permissions, dict):
        if any(value is True for value in permissions.values()):
            package_flags.add("declared_permission_enabled")
        if any(value == "unknown" for value in permissions.values()):
            soft_flags.add("source_permissions_unknown")
    else:
        soft_flags.add("source_permissions_missing")

    payload_text, attribution_count = _read_allowed_payload_text(payload_files, asset_dir)
    payload_text += "\n" + metadata_wrapper
    if attribution_count:
        soft_flags.add("attribution_links_isolated")
    if collect_license_evidence(asset_dir):
        soft_flags.add("license_evidence_isolated_not_cleared")
    for flag, pattern in _HARD_PATTERNS:
        scan = {"mutation_or_automation": _operation_scan_text, "url_or_network": _network_scan_text,
                "high_stakes_domain": _domain_scan_text}.get(flag)
        body_scan = scan(body_text) if scan else body_text
        payload_scan = scan(payload_text) if scan else payload_text
        if flag == "mutation_or_automation" and (body_scan != body_text or payload_scan != payload_text):
            soft_flags.add("editorial_action_terms_disambiguated")
        if flag == "url_or_network":
            body_tokens, payload_tokens = _token_scan_text(body_text), _token_scan_text(payload_text)
            if body_tokens != body_text or payload_tokens != payload_text:
                soft_flags.add("noncredential_token_terms_disambiguated")
            if body_scan != body_tokens or payload_scan != payload_tokens:
                soft_flags.add("browser_technology_terms_disambiguated")
        if pattern.search(body_scan):
            body_flags.add(flag)
        if pattern.search(payload_scan):
            payload_flags.add(flag)
    if body_lines > 260:
        body_flags.add("body_too_long_for_fast_lane")
    if re.search(r"\b\d+(?:\.\d+)?\s*%|\b\d+(?:\.\d+)?x\b", _numeric_claims_scan_text(body_text), re.IGNORECASE):
        body_flags.add("numeric_claims_require_source_check")
        soft_flags.add("numeric_claims_require_source_check")
    if not manifest.get("description"):
        soft_flags.add("missing_description")

    review_only_body_flags = {"body_too_long_for_fast_lane", "numeric_claims_require_source_check"}
    payload_blockers = payload_flags - {"payload_present"}
    package_decision = "defer" if package_flags or payload_blockers else "reviewable"
    if body_sha256 is None or body_flags - review_only_body_flags:
        body_treatment = "defer"
    elif body_flags:
        body_treatment = "advisory"
    else:
        body_treatment = "preserve"
    if package_decision == "defer" or body_treatment == "defer":
        overall_decision = "defer"
    elif body_treatment == "advisory":
        overall_decision = "advisory_review"
    else:
        overall_decision = "preserve_candidate"
    hard_flags = package_flags | (body_flags - review_only_body_flags) | payload_blockers
    group = _group_for(manifest, plugin, body_text)
    return Admission(
        capability_id=capability_id,
        capability_type=asset_type,
        source_path=source_path,
        group=f"{asset_type}:{group}",
        decision="eligible" if overall_decision == "preserve_candidate" else "defer",
        body_sha256=body_sha256,
        body_lines=body_lines,
        payload_file_count=payload_file_count,
        payload_files=tuple(path.relative_to(asset_dir).as_posix() for path in payload_files),
        package_flags=tuple(sorted(package_flags)),
        body_flags=tuple(sorted(body_flags)),
        payload_flags=tuple(sorted(payload_flags)),
        package_decision=package_decision,
        body_treatment=body_treatment,
        overall_decision=overall_decision,
        hard_flags=tuple(sorted(hard_flags)),
        soft_flags=tuple(sorted(soft_flags)),
    )


def _allowed_payload_file(path: Path, asset_dir: Path) -> bool:
    relative = path.relative_to(asset_dir).as_posix()
    if relative in {"payload/.codebuddy-plugin/plugin.json", "payload/README.md"} or _is_license_document(path, asset_dir):
        return True
    parts = Path(relative).parts
    return len(parts) == 3 and parts[:2] == ("payload", "avatars") and path.suffix.lower() in _IMAGE_SUFFIXES | {""}


def _is_license_document(path: Path, asset_dir: Path) -> bool:
    parts = path.relative_to(asset_dir).parts
    if not (len(parts) == 2 and parts[0] == "payload" or
            len(parts) == 3 and parts[:2] in {("payload", "license"), ("payload", "licenses")}):
        return False
    name = path.name.lower()
    if name not in {"license", "license.txt", "license.md", "copying", "copying.txt"} and not name.endswith(".license"):
        return False
    try:
        if _has_symlink_component(path, asset_dir) or path.stat().st_size > 65536:
            return False
        text = path.read_text(encoding="utf-8")
        return bool(text.strip()) and "\0" not in text
    except (OSError, UnicodeDecodeError):
        return False


def collect_license_evidence(asset_dir: Path) -> dict[str, str]:
    """Fingerprint inert license documents; this does not adjudicate rights."""
    payload = asset_dir / "payload"
    return {path.relative_to(payload).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(payload.rglob("*"))
            if path.is_file() and _is_license_document(path, asset_dir)}


def _has_symlink_component(path: Path, root: Path) -> bool:
    current = path
    while current != root:
        if current.is_symlink():
            return True
        current = current.parent
    return False


def _read_plugin(asset_dir: Path) -> dict[str, Any] | None:
    path = asset_dir / "payload" / ".codebuddy-plugin" / "plugin.json"
    if not path.is_file() or _has_symlink_component(path, asset_dir):
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _read_allowed_payload_text(paths: Iterable[Path], asset_dir: Path) -> tuple[str, int]:
    chunks: list[str] = []
    attribution_count = 0
    for path in paths:
        # plugin.json is parsed structurally above; scanning its field names
        # would classify an empty "skills": [] declaration as a dependency.
        if _is_license_document(path, asset_dir):
            continue
        if not _allowed_payload_file(path, asset_dir) or path.suffix.lower() not in {".md", ".txt", ".toml", ".yaml", ".yml"}:
            continue
        try:
            text = path.read_text(encoding="utf-8")
            if path.name == "README.md":
                lines = []
                attribution = False
                for line in text.splitlines(keepends=True):
                    if re.match(r"^#{1,6}\s", line):
                        attribution = bool(re.fullmatch(
                            r"##\s+(?:致谢|Attribution|Acknowledgements|Acknowledgments)\s*", line, re.IGNORECASE))
                    reference = re.fullmatch(
                        r"\s*[-*]\s+\[[^\]\n]{1,80}\]\((?P<url>https://github\.com/[\w.-]+/[\w.-]+/?)\)"
                        r"(?:[（(](?:MIT|Apache(?:-2\.0)?|BSD(?:-3-Clause)?)(?: License)?[）)])?\s*", line,
                    ) if attribution else None
                    if reference:
                        line = line.replace(reference.group("url"), "source reference", 1)
                        attribution_count += 1
                    lines.append(line)
                text = "".join(lines)
            chunks.append(text)
        except (OSError, UnicodeDecodeError):
            chunks.append("<unreadable payload text>")
    return "\n".join(chunks), attribution_count


def _group_for(manifest: dict[str, Any], plugin: dict[str, Any], body_text: str) -> str:
    category = plugin.get("categoryId") if isinstance(plugin, dict) else None
    if isinstance(category, str) and category.strip():
        return f"category-{category.strip().lower()}"
    text = " ".join(
        str(value)
        for value in (
            manifest.get("name", ""),
            manifest.get("description", ""),
            " ".join(str(tag) for tag in manifest.get("tags", []) if isinstance(tag, str)),
            body_text[:4000],
        )
    ).lower()
    for group, signals in _GROUP_RULES:
        if any(signal.lower() in text for signal in signals):
            return group
    return "unclassified"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source-tree", default="staging")
    parser.add_argument("--type", dest="capability_type", choices=sorted(set(DIRECTORY_TYPES.values())))
    args = parser.parse_args()
    report = assess_repository(args.root, source_tree=args.source_tree, capability_type=args.capability_type)
    args.output.mkdir(parents=True, exist_ok=True)
    output = args.output / "batch-admission.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
