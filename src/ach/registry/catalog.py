from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any, Mapping


VALID_CATALOG_STATUSES = {
    "indexed",
    "candidate",
    "pilot",
    "enabled",
    "suspended",
    "deprecated",
}
VALID_READINESS = {
    "ready",
    "setup_required",
    "credentials_required",
    "platform_bound",
    "unknown",
}
VALID_EXECUTION_MODES = {
    "prompt_only",
    "local_read",
    "local_write",
    "network",
    "shell",
    "subprocess",
    "transactional",
    "unknown",
}
_ALLOWED_ANNOTATION_FIELDS = {
    "domains",
    "functions",
    "status",
    "readiness",
    "execution_mode",
    "risk_flags",
}
_VALID_ASSET_TYPES = {"workflow", "expert", "skill", "recipe"}

_DOMAIN_RULES = (
    ("web", ("frontend", "front-end", "web", "html", "landing-page", "react", "next.js", "网页", "网站")),
    ("software", ("code", "coding", "developer", "program", "software", "编程", "开发", "软件")),
    ("research", ("research", "scholar", "paper", "academic", "研究", "论文", "学术")),
    ("writing", ("writing", "writer", "copy", "content", "draft", "写作", "文案", "内容")),
    ("marketing", ("marketing", "seo", "brand", "growth", "营销", "品牌", "增长")),
    ("finance", ("finance", "tax", "accounting", "banking", "金融", "税务", "会计")),
    ("legal", ("legal", "law", "patent", "contract", "法律", "专利", "合同")),
    ("security", ("security", "cyber", "vulnerability", "安全", "漏洞")),
    ("education", ("study", "learning", "teacher", "education", "学习", "教育", "教学")),
    ("design", ("design", "ui", "ux", "visual", "设计", "视觉")),
    ("productivity", ("planner", "assistant", "workflow", "productivity", "计划", "助手", "效率")),
)

_FUNCTION_RULES = (
    ("generation", ("generate", "generator", "create", "draft", "writing", "生成", "创建", "撰写")),
    ("analysis", ("analysis", "analyze", "research", "audit", "分析", "研究", "审计")),
    ("search", ("search", "finder", "watcher", "检索", "搜索", "查找", "监测")),
    ("planning", ("plan", "planner", "strateg", "roadmap", "规划", "策略", "路线")),
    ("coding", ("code", "coding", "developer", "program", "script", "编程", "开发", "脚本")),
    ("review", ("review", "critic", "checklist", "评审", "审核", "检查")),
    ("summarization", ("summar", "digest", "摘要", "总结", "概括")),
    ("communication", ("email", "social", "community", "邮件", "社交", "社区")),
)


class CatalogAnnotationError(ValueError):
    """Raised when the versioned catalog sidecar is malformed."""


def load_catalog_annotations(root: Path) -> dict[tuple[str, str], dict[str, Any]]:
    """Load reviewed sidecar annotations without reading or executing assets."""

    path = root / "catalog" / "annotations.toml"
    if not path.is_file():
        return {}
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CatalogAnnotationError(f"invalid catalog annotations: {path}: {exc}") from exc

    assets = raw.get("assets", {})
    if not isinstance(assets, dict):
        raise CatalogAnnotationError(f"catalog assets must be a table: {path}")

    annotations: dict[tuple[str, str], dict[str, Any]] = {}
    for key, value in assets.items():
        if not isinstance(key, str) or ":" not in key:
            raise CatalogAnnotationError(f"catalog asset key must be '<type>:<id>': {key!r}")
        asset_type, capability_id = key.split(":", 1)
        if not asset_type or not capability_id:
            raise CatalogAnnotationError(f"catalog asset key must be '<type>:<id>': {key!r}")
        if asset_type not in _VALID_ASSET_TYPES:
            raise CatalogAnnotationError(f"unsupported catalog asset type: {asset_type!r}")
        if not isinstance(value, dict):
            raise CatalogAnnotationError(f"catalog annotation must be a table: {key}")
        unknown = sorted(set(value) - _ALLOWED_ANNOTATION_FIELDS)
        if unknown:
            raise CatalogAnnotationError(f"unsupported catalog fields for {key}: {', '.join(unknown)}")
        annotations[(asset_type, capability_id)] = _validate_annotation(value, key)
    return annotations


def build_catalog_metadata(
    *,
    manifest_catalog: Mapping[str, Any],
    sidecar_override: Mapping[str, Any] | None,
    formal: bool,
    trust_level: str,
    name: str,
    description: str,
    tags: list[str],
    declared_domains: list[str],
    permissions: Mapping[str, Any],
    dependencies: list[str],
) -> dict[str, Any]:
    """Build a shallow, explicit catalog card from manifest and sidecar data.

    Sidecar values are maintainer annotations and take precedence over the
    optional manifest ``[catalog]`` table. Missing classifications use a
    deliberately small keyword heuristic and are marked as ``heuristic``.
    """

    manifest_catalog = _validate_annotation(dict(manifest_catalog), "manifest.catalog")
    sidecar = _validate_annotation(dict(sidecar_override or {}), "catalog sidecar")
    merged = dict(manifest_catalog)
    merged.update(sidecar)
    text = " ".join([name, description, *tags, *declared_domains]).lower()

    domains = list(merged["domains"]) if "domains" in merged else list(declared_domains)
    functions = list(merged["functions"]) if "functions" in merged else []
    inferred = False
    if not domains:
        domains = _infer_labels(text, _DOMAIN_RULES)
        inferred = bool(domains)
    if not functions:
        functions = _infer_labels(text, _FUNCTION_RULES)
        inferred = True if functions else inferred

    status = merged.get("status")
    if status is None:
        status = "enabled" if formal and trust_level in {"reviewed", "trusted"} else "indexed"

    readiness = merged.get("readiness")
    if readiness is None:
        readiness = _infer_readiness(trust_level, permissions, dependencies)

    execution_mode = merged.get("execution_mode")
    if execution_mode is None:
        execution_mode = _infer_execution_mode(permissions)

    risk_flags = list(merged["risk_flags"]) if "risk_flags" in merged else _infer_risk_flags(permissions)
    if sidecar:
        origin = "sidecar"
    elif manifest_catalog or declared_domains:
        origin = "manifest"
    elif inferred:
        origin = "heuristic"
    else:
        origin = "default"

    return {
        "domains": domains,
        "functions": functions,
        "catalog_status": str(status),
        "readiness": str(readiness),
        "execution_mode": str(execution_mode),
        "risk_flags": risk_flags,
        "catalog_origin": origin,
    }


def _validate_annotation(value: Mapping[str, Any], key: str) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for field_name in ("domains", "functions", "risk_flags"):
        if field_name in value:
            result[field_name] = _string_list(value[field_name], f"{key}.{field_name}")
    for field_name, allowed in (
        ("status", VALID_CATALOG_STATUSES),
        ("readiness", VALID_READINESS),
        ("execution_mode", VALID_EXECUTION_MODES),
    ):
        if field_name in value:
            field_value = value[field_name]
            if not isinstance(field_value, str) or field_value not in allowed:
                raise CatalogAnnotationError(f"invalid {key}.{field_name}: {field_value!r}")
            result[field_name] = field_value
    return result


def _string_list(value: Any, field_name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise CatalogAnnotationError(f"{field_name} must be an array of strings")
    return list(value)


def _infer_labels(text: str, rules: tuple[tuple[str, tuple[str, ...]], ...]) -> list[str]:
    return [label for label, signals in rules if any(signal in text for signal in signals)]


def _infer_readiness(
    trust_level: str,
    permissions: Mapping[str, Any],
    dependencies: list[str],
) -> str:
    if trust_level not in {"reviewed", "trusted"}:
        return "unknown"
    if permissions.get("credentials") is True:
        return "credentials_required"
    if dependencies:
        return "setup_required"
    if any(value == "unknown" for value in permissions.values()):
        return "unknown"
    return "ready"


def _infer_execution_mode(permissions: Mapping[str, Any]) -> str:
    if permissions.get("transactional") is True:
        return "transactional"
    if permissions.get("subprocess") is True:
        return "subprocess"
    if permissions.get("shell") is True:
        return "shell"
    if permissions.get("network") is True:
        return "network"
    if permissions.get("filesystem_write") is True:
        return "local_write"
    if permissions.get("filesystem_read") is True:
        return "local_read"
    if any(value == "unknown" for value in permissions.values()):
        return "unknown"
    return "prompt_only"


def _infer_risk_flags(permissions: Mapping[str, Any]) -> list[str]:
    flag_map = {
        "filesystem_read": "filesystem_read",
        "filesystem_write": "filesystem_write",
        "network": "network_access",
        "shell": "shell_execution",
        "subprocess": "subprocess_execution",
        "credentials": "credentials",
        "transactional": "transactional",
    }
    flags = [flag for permission, flag in flag_map.items() if permissions.get(permission) is True]
    if any(value == "unknown" for value in permissions.values()):
        flags.append("unknown_permissions")
    return sorted(set(flags))
