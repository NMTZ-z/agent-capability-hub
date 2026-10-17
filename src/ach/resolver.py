from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any, Iterable

from .agent_identity import GENERIC_MCP, normalize_agent, runtime_agent
from .registry.models import Capability


MAX_WORKFLOWS = 1
MAX_EXPERTS = 1
MAX_SKILLS = 3
MAX_REJECTED_CANDIDATES = 20
MIN_MATCH_SCORE = 8

_TYPE_ORDER = {"workflow": 0, "expert": 1, "skill": 2, "recipe": 3}
_SELECTION_LIMITS = {
    "workflow": MAX_WORKFLOWS,
    "expert": MAX_EXPERTS,
    "skill": MAX_SKILLS,
}
_FIELD_WEIGHTS = {
    "id": 6,
    "name": 6,
    "tags": 5,
    "domains": 5,
    "description": 3,
    "body": 1,
}
_LOW_SIGNAL_TOKENS = {
    "ai",
    "规划",
    "帮我",
    "这个",
    "这份",
    "这次",
    "请",
    "优化",
    "设计",
    "需要",
    "生成",
    "根据",
    "用户",
    "提供",
    "据用",
    "户提",
    "供的",
}
_ASCII_TOKEN = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", flags=re.IGNORECASE)
_CJK_SEQUENCE = re.compile(r"[\u3400-\u9fff]+")
# Known platform markers for body-only capabilities that may be consumed
# through a read-only MCP path. Keep this list explicit so a generic word
# such as "design" cannot act as a cross-platform compatibility signal.
_READ_ONLY_MCP_MARKER_GROUPS = (
    frozenset(("xiaohongshu", "小红书")),
    frozenset(("xr", "ar", "vr")),
    frozenset(("instagram",)),
    frozenset(("twitter", "推特")),
    frozenset(("visionos",)),
    frozenset(("webxr",)),
    frozenset(("swiftterm", "terminal")),
)
# These can support ranking after a domain cue exists, but cannot establish
# relevance on their own. Keep them out of the scoring stop list so existing
# rankings among relevant candidates remain stable.
_CONTEXT_WEAK_TOKENS = _LOW_SIGNAL_TOKENS | {
    "检查", "审查", "安全", "约束", "输出", "输入", "信息", "事实",
    "最小", "缺失", "区分", "修改", "要求", "实和", "息提", "和输", "和缺",
    "一致", "致性", "一致性",
    "整理", "问题", "概念", "自然", "梳理", "结构", "建议", "计划",
    "结果", "假设", "数据", "能力", "验证", "测试", "风险",
    "方案", "清单", "分析", "进行",
}
_CONTEXT_TAG_PREFIX = "context:"


def _anchor_groups(*groups: tuple[str, ...]) -> tuple[frozenset[str], ...]:
    return tuple(frozenset(group) for group in groups)


# A small precision layer for broad, high-collision capabilities. Each group
# is an alternative set of task cues; a single generic overlap (for example
# "依赖", "文案" or "视觉") is not enough. This is intentionally separate
# from the score so ranking among genuinely relevant capabilities is stable.
_CONTEXT_ANCHORS: dict[str, tuple[frozenset[str], ...]] = {
    "personal-knowledge-architect": _anchor_groups(
        ("zettelkasten",), ("para",), ("pkm",), ("moc",), ("第二大脑",),
        ("知识", "笔记"), ("知识", "体系"), ("知识管理",), ("知识框架",),
    ),
    "feedback-synthesis-analyst": _anchor_groups(
        ("问卷",), ("客户", "访谈"), ("用户", "反馈"), ("主题", "归纳"),
        ("痛点", "证据"),
    ),
    "marketing-reviewer": _anchor_groups(
        ("广告",), ("促销",), ("消费者",), ("广告合规",), ("投放",),
        ("误导",), ("广告", "文案"),
    ),
    "ad-creative-strategist": _anchor_groups(
        ("广告",), ("投放",), ("素材", "测试"), ("受众",), ("卖点",),
    ),
    "ecommerce-copywriter": _anchor_groups(
        ("电商",), ("商品",), ("淘宝",), ("拼多多",), ("京东",),
        ("促销",), ("卖点",), ("详情", "页"),
    ),
    "knowledge-framework-builder": _anchor_groups(
        ("知识", "框架"), ("知识", "体系"), ("课程",), ("教材",),
        ("知识点",), ("笔记", "知识"), ("依赖", "关系"),
    ),
    "idea-validator": _anchor_groups(
        ("创业",), ("点子",), ("想法", "验证"), ("用户", "需求"),
        ("最小", "实验"), ("价值", "假设"), ("问题", "价值"),
    ),
    "humanizer": _anchor_groups(
        ("自然",), ("ai", "腔"), ("宣传", "腔"), ("人类",), ("润色",),
    ),
    "x-longform-post": _anchor_groups(
        ("x",), ("twitter",), ("线程",), ("创始人",), ("钩子",),
    ),
    "english-exam-writing-reviewer": _anchor_groups(
        ("英语",), ("英文",), ("考试",), ("作文", "语法"), ("作文", "词汇"),
    ),
    "grill-me": _anchor_groups(
        ("追问",), ("压力", "测试"), ("压力测试",), ("假设", "风险"),
        ("退出", "条件"), ("反驳",), ("质疑",),
    ),
    "travel-planning": _anchor_groups(
        ("travel",), ("旅行",), ("行程",), ("itinerary",), ("景点",),
        ("多城市",), ("打包",), ("签证",), ("换乘",), ("出行", "天数"),
    ),
    "ai-meeting-notes": _anchor_groups(
        ("会议",), ("转写",), ("纪要",), ("行动项",), ("负责人",),
        ("截止", "日期"), ("邮件", "线程"), ("聊天", "记录"),
    ),
    "webapp-testing": _anchor_groups(
        ("端到端",), ("视觉", "回归"), ("用户", "旅程"), ("测试", "策略"),
        ("api", "测试"), ("网页", "测试"), ("web", "测试"), ("应用", "测试"),
        ("浏览器", "测试"),
    ),
    "brand-guidelines": _anchor_groups(
        ("品牌",), ("颜色",), ("字体", "颜色"), ("视觉", "规范"),
        ("品牌", "语气"),
    ),
    "canvas-design": _anchor_groups(
        ("海报",), ("插画",), ("构图",), ("摄影", "灯光"), ("静态", "视觉"),
    ),
    "content-repurposer": _anchor_groups(
        ("长文", "改写"), ("访谈", "改写"), ("播客",), ("多平台", "短内容"),
        ("摘要", "短文"), ("公众号", "社交"),
    ),
    "tdd": _anchor_groups(
        ("红绿", "重构"), ("行为", "测试"), ("测试", "先行"),
        ("测试", "驱动"), ("tdd",),
    ),
    "product-management": _anchor_groups(
        ("prd",), ("roadmap",), ("路线图",), ("需求", "功能"),
        ("需求", "指标"), ("需求管理",), ("backlog",), ("sprint",),
        ("指标", "体系"),
    ),
    "xiaohongshu-metrics-reviewer": _anchor_groups(
        ("数据",), ("指标",), ("阅读",), ("收藏",), ("曝光",),
        ("涨粉",), ("复盘",), ("实验",),
    ),
    "xiaohongshu-account-ops": _anchor_groups(
        ("账号",), ("定位",), ("内容", "支柱"), ("发布", "节奏"),
        ("运营",), ("复盘", "闸门"), ("发布", "计划"),
    ),
    "xiaohongshu-topic-planner": _anchor_groups(
        ("选题",), ("日历",), ("栏目",), ("系列", "内容"),
        ("内容", "支柱"), ("节点", "规划"), ("7", "天"),
    ),
    "xiaohongshu-comment-reply-drafter": _anchor_groups(
        ("评论",), ("回复",), ("回应",), ("争议",), ("舆情",),
    ),
    "xiaohongshu-content-reviewer": _anchor_groups(
        ("审查",), ("夸大",), ("隐私",), ("版权",), ("广告",),
        ("发布前",), ("内容审查",),
    ),
    "xiaohongshu-note-writer": _anchor_groups(
        ("标题",), ("封面",), ("正文",), ("笔记",), ("种草",), ("标签",),
    ),
    # The generic content Expert remains useful for account planning and
    # review, but should not outrank the dedicated note/reply/metrics Skills.
    "content-writer": _anchor_groups(
        ("选题",), ("栏目",), ("审查",), ("种草",),
    ),
    "xr-interface-architect": _anchor_groups(
        ("xr",), ("ar",), ("vr",), ("沉浸",), ("空间", "交互"),
        ("手势",), ("凝视",),
    ),
    "xr-cockpit-interaction-expert": _anchor_groups(
        ("xr", "座舱"), ("xr", "驾驶舱"), ("cockpit",), ("模拟器",),
        ("座舱",), ("仪表盘", "操纵杆"),
    ),
    "instagram-operations-expert": _anchor_groups(
        ("instagram",), ("instagram", "内容"), ("instagram", "reels"),
        ("instagram", "stories"),
    ),
    "twitter-operations-expert": _anchor_groups(
        ("twitter",), ("推特",), ("twitter", "话题"), ("twitter", "thread"),
    ),
    "terminal-integration-expert": _anchor_groups(
        ("swiftterm",), ("terminal", "仿真"), ("terminal", "emulation"),
        ("vt100",), ("xterm",), ("ssh", "terminal"),
    ),
    "vision-os-spatial-engineer": _anchor_groups(
        ("visionos",), ("liquid", "glass"), ("swiftui", "体积"),
        ("realitykit",), ("空间", "计算"),
    ),
    "xr-immersive-developer": _anchor_groups(
        ("webxr",), ("web", "xr"), ("xr",), ("ar", "vr"),
        ("沉浸",), ("空间", "计算"),
    ),
    "expert:prompt-engineering-expert": _anchor_groups(
        ("prompt",), ("提示词",), ("system", "prompt"),
        ("自定义", "指令"), ("提示", "评估"), ("instructions",), ("调试",),
    ),
    "skill:prompt-engineering-expert": _anchor_groups(
        ("prompt", "skill"), ("提示词", "技能"), ("prompt", "工程"),
        ("提示", "技能"),
    ),
    "agent-mbti": _anchor_groups(
        ("mbti",), ("人格",), ("性格",), ("沟通", "偏好"),
        ("agent", "沟通"),
    ),
}


@dataclass(frozen=True)
class SelectedCapability:
    id: str
    type: str
    name: str
    reasons: tuple[str, ...]
    trust_level: str
    compatibility: dict[str, Any]
    dependencies: tuple[str, ...]
    catalog_status: str
    readiness: str
    execution_mode: str
    risk_flags: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "name": self.name,
            "reasons": list(self.reasons),
            "trust_level": self.trust_level,
            "compatibility": dict(self.compatibility),
            "dependencies": list(self.dependencies),
            "catalog_status": self.catalog_status,
            "readiness": self.readiness,
            "execution_mode": self.execution_mode,
            "risk_flags": list(self.risk_flags),
        }


@dataclass(frozen=True)
class RejectedCandidate:
    id: str
    type: str
    name: str
    reason: str
    evidence: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type,
            "name": self.name,
            "reason": self.reason,
            "evidence": list(self.evidence),
        }


@dataclass(frozen=True)
class CapabilityPlan:
    task_text: str
    agent: str | None
    selected: tuple[SelectedCapability, ...]
    rejected: tuple[RejectedCandidate, ...]
    missing: tuple[str, ...]
    include_pilot: bool = False
    rejected_total: int | None = None

    def to_dict(self) -> dict[str, Any]:
        rejected = [item.to_dict() for item in self.rejected]
        rejected_total = len(rejected) if self.rejected_total is None else self.rejected_total
        rejected_returned = len(rejected)
        return {
            "task_text": self.task_text,
            "agent": self.agent,
            "include_pilot": self.include_pilot,
            "selected": [item.to_dict() for item in self.selected],
            "rejected": rejected,
            "rejected_summary": {
                "total": rejected_total,
                "returned": rejected_returned,
                "omitted": rejected_total - rejected_returned,
                "truncated": rejected_total > rejected_returned,
                "limit": MAX_REJECTED_CANDIDATES,
            },
            "missing": list(self.missing),
        }


@dataclass(frozen=True)
class _Evaluation:
    capability: Capability
    score: int
    evidence: tuple[str, ...]
    reason: str | None = None


def resolve_task(
    task_text: str,
    capabilities: Iterable[Capability],
    agent: str | None = None,
    *,
    include_pilot: bool = False,
) -> CapabilityPlan:
    """Build a deterministic, explainable capability plan.

    This function only evaluates normalized metadata. It never executes a
    capability, installs a Skill, accesses an Agent directory, or performs
    network I/O. Callers are responsible for loading the repository's indexed
    capabilities and pass that snapshot here.
    """

    if not isinstance(task_text, str) or not task_text.strip():
        raise ValueError("task_text must be a non-empty string")
    if not isinstance(include_pilot, bool):
        raise ValueError("include_pilot must be a boolean")
    normalized_task = unicodedata.normalize("NFKC", task_text).strip()
    normalized_agent = agent.strip() if isinstance(agent, str) else agent
    if normalized_agent == "":
        normalized_agent = None
    if normalized_agent is not None:
        normalized_agent = normalize_agent(normalized_agent)

    task_tokens = _tokenize(normalized_task)
    context_tokens = task_tokens | ({"小红书"} if "小红书" in normalized_task else set())
    evaluations: list[_Evaluation] = []
    for capability in capabilities:
        score, evidence = _match(capability, task_tokens)
        if not _has_task_context(capability, context_tokens):
            score, evidence = 0, ()
        reason = _eligibility_reason(
            capability,
            normalized_agent,
            task_tokens=context_tokens,
            include_pilot=include_pilot,
        )
        evaluations.append(_Evaluation(capability, score, evidence, reason))

    selected_evaluations: list[_Evaluation] = []
    rejected: list[RejectedCandidate] = []
    for capability_type in ("workflow", "expert", "skill"):
        eligible = sorted(
            (
                item
                for item in evaluations
                if item.capability.type == capability_type
                and item.reason is None
                and item.score >= MIN_MATCH_SCORE
            ),
            key=_evaluation_sort_key,
        )
        limit = _SELECTION_LIMITS[capability_type]
        selected_evaluations.extend(eligible[:limit])
        for item in eligible[limit:]:
            rejected.append(
                RejectedCandidate(
                    id=item.capability.id,
                    type=item.capability.type,
                    name=item.capability.name,
                    reason="selection_limit",
                    evidence=item.evidence,
                )
            )

    selected_keys = {(item.capability.type, item.capability.id) for item in selected_evaluations}
    for item in evaluations:
        key = (item.capability.type, item.capability.id)
        if key in selected_keys or item.score <= 0:
            continue
        if item.reason is not None:
            rejected.append(
                RejectedCandidate(
                    id=item.capability.id,
                    type=item.capability.type,
                    name=item.capability.name,
                    reason=item.reason,
                    evidence=item.evidence,
                )
            )
        elif item.score < MIN_MATCH_SCORE:
            rejected.append(
                RejectedCandidate(
                    id=item.capability.id,
                    type=item.capability.type,
                    name=item.capability.name,
                    reason="below_match_threshold",
                    evidence=item.evidence,
                )
            )

    rejected.sort(key=_rejected_sort_key)
    rejected_total = len(rejected)
    rejected = rejected[:MAX_REJECTED_CANDIDATES]
    selected = tuple(
        SelectedCapability(
            id=item.capability.id,
            type=item.capability.type,
            name=item.capability.name,
            reasons=item.evidence,
            trust_level=item.capability.trust_level,
            compatibility=dict(item.capability.compatibility),
            dependencies=tuple(item.capability.dependencies),
            catalog_status=item.capability.catalog_status,
            readiness=item.capability.readiness,
            execution_mode=item.capability.execution_mode,
            risk_flags=tuple(item.capability.risk_flags),
        )
        for item in selected_evaluations
    )
    missing = () if selected else ("no eligible capability matched task",)
    return CapabilityPlan(
        task_text=normalized_task,
        agent=normalized_agent,
        include_pilot=include_pilot,
        selected=selected,
        rejected=tuple(rejected),
        missing=missing,
        rejected_total=rejected_total,
    )


def _eligibility_reason(
    capability: Capability,
    agent: str | None,
    *,
    task_tokens: set[str] | None = None,
    include_pilot: bool = False,
) -> str | None:
    if capability.trust_level == "blocked":
        return "blocked"
    if capability.trust_level not in {"reviewed", "trusted"}:
        return "not_formal_or_unreviewed"
    if not _is_formal_asset(capability):
        return "not_formal_or_unreviewed"
    allowed_catalog_statuses = {"enabled"}
    if include_pilot:
        allowed_catalog_statuses.add("pilot")
    if capability.catalog_status not in allowed_catalog_statuses:
        return "not_enabled"
    # An explicit platform is needed even for agent-agnostic/native paths.
    if "xiaohongshu" in capability.tags and not _has_read_only_mcp_context(capability, task_tokens or set()):
        return "missing_platform_context"
    if agent is None:
        return None

    runtime = runtime_agent(agent)
    value = capability.compatibility.get(runtime)
    if value is True:
        return None
    if value is False and runtime != GENERIC_MCP:
        return "incompatible"
    # A body-only Skill may be read through any MCP client without implying
    # that the client has a native filesystem adapter or install target.
    if (
        capability.compatibility.get("read_only_mcp") is True
        and capability.compatibility.get("read_only_mcp_scope") == "universal"
    ):
        return None
    if (
        capability.compatibility.get("read_only_mcp") is True
        and task_tokens is not None
        and _has_read_only_mcp_context(capability, task_tokens)
    ):
        return None
    if value is False:
        return "incompatible"
    return "unknown_compatibility"


def _has_read_only_mcp_context(capability: Capability, task_tokens: set[str]) -> bool:
    """Require an explicit known-platform signal before MCP fallback."""

    markers: set[str] = set()
    for tag in capability.tags:
        normalized = unicodedata.normalize("NFKC", tag).lower()
        for marker_group in _READ_ONLY_MCP_MARKER_GROUPS:
            if any(
                normalized == marker
                or (marker == "小红书" and marker in normalized)
                for marker in marker_group
            ):
                markers.update(marker_group)
    return bool(markers & task_tokens)


def _has_task_context(capability: Capability, task_tokens: set[str]) -> bool:
    """Require a descriptive cue, not body boilerplate or an ID fragment."""

    if capability.id.lower() in task_tokens:
        return True
    # A trailing boundary/checklist clause does not define the task domain
    # (e.g. ecommerce copy includes an advertising check, not ad strategy).
    description = re.split(r"[;；]|[，,]\s*(?:并|不|本版本)", capability.description, maxsplit=1)[0]
    description_tokens = _tokenize(description)
    # Plural nouns in English descriptions may corroborate a singular ID
    # fragment (prompt/prompts); this does not alter the ranking score.
    description_tokens.update(
        token[:-1] for token in tuple(description_tokens)
        if token.isascii() and token.endswith("s") and len(token) > 4
        and not token.endswith(("ss", "is", "us"))
    )
    context_tokens = set(description_tokens)
    for tag in capability.tags:
        normalized = unicodedata.normalize("NFKC", tag).lower()
        # Whole tags are context; partial tags require corroboration in the
        # description. 压力测试 alone must not match a pressure vessel task.
        context_tokens.add(normalized)
    if not any(
        token not in _CONTEXT_WEAK_TOKENS and not _is_single_cjk_token(token)
        and not (_CJK_SEQUENCE.fullmatch(token) and
                 (token[0] in "的和与及为把给用从对按先再" or token[-1] in "的和与及为把给用从对按先再"))
        for token in task_tokens & context_tokens
    ):
        return False

    # Normalized bulk cohorts may declare their own explicit context anchors
    # in metadata.  Treat these as alternatives and require one complete
    # anchor before a narrow card can compete with generic capabilities.
    context_anchors = []
    for tag in capability.tags:
        normalized = unicodedata.normalize("NFKC", tag).lower()
        if normalized.startswith(_CONTEXT_TAG_PREFIX):
            anchor = normalized[len(_CONTEXT_TAG_PREFIX):].strip()
            if anchor:
                context_anchors.append(_context_anchor_tokens(anchor))
    if context_anchors and not any(anchor <= task_tokens for anchor in context_anchors):
        return False

    anchors = _CONTEXT_ANCHORS.get(f"{capability.type}:{capability.id}")
    if anchors is None:
        anchors = _CONTEXT_ANCHORS.get(capability.id)
    if anchors is None:
        return True
    # Content-writer is not platform-bound outside the existing generic
    # matching path; its narrower rule only applies when the task names
    # Xiaohongshu and therefore competes with the dedicated Skills below.
    if capability.id == "content-writer" and not _has_read_only_mcp_context(capability, task_tokens):
        return True
    return any(anchor <= task_tokens for anchor in anchors)


def _is_formal_asset(capability: Capability) -> bool:
    parts = PurePosixPath(capability.asset_path.replace("\\", "/")).parts
    return bool(parts) and parts[0] == "library"


def _match(capability: Capability, task_tokens: set[str]) -> tuple[int, tuple[str, ...]]:
    fields = (
        ("id", capability.id),
        ("name", capability.name),
        ("tags", " ".join(capability.tags)),
        ("domains", " ".join(capability.domains)),
        ("description", capability.description),
        ("body", capability.body),
    )
    score = 0
    evidence: list[str] = []
    for field_name, value in fields:
        matches = sorted(
            (
                token
                for token in task_tokens & _tokenize(value)
                if not _is_single_cjk_token(token) and token not in _LOW_SIGNAL_TOKENS
            ),
            key=lambda token: (-len(token), token),
        )
        if not matches:
            continue
        bounded_matches = matches[:8]
        field_score = sum(2 if len(token) > 1 else 1 for token in bounded_matches)
        score += _FIELD_WEIGHTS[field_name] * field_score
        evidence.append(f"matched {field_name}: {', '.join(bounded_matches)}")
    return score, tuple(evidence)


def _is_single_cjk_token(token: str) -> bool:
    return len(token) == 1 and bool(_CJK_SEQUENCE.fullmatch(token))


def _context_anchor_tokens(anchor: str) -> set[str]:
    """Tokenize a metadata anchor without requiring a long CJK sentence token."""

    normalized = unicodedata.normalize("NFKC", anchor).lower()
    tokens = set(_ASCII_TOKEN.findall(normalized))
    for match in _CJK_SEQUENCE.finditer(normalized):
        sequence = match.group(0)
        if len(sequence) == 1:
            tokens.add(sequence)
        else:
            tokens.update(sequence[index : index + 2] for index in range(len(sequence) - 1))
    return tokens


def _tokenize(text: str) -> set[str]:
    normalized = unicodedata.normalize("NFKC", text).lower()
    tokens: set[str] = set()
    for match in _ASCII_TOKEN.finditer(normalized):
        token = match.group(0)
        tokens.add(token)
        tokens.update(part for part in re.split(r"[-_]+", token) if part)
    for match in _CJK_SEQUENCE.finditer(normalized):
        sequence = match.group(0)
        tokens.update(sequence)
        tokens.update(sequence[index : index + 2] for index in range(len(sequence) - 1))
        if len(sequence) <= 16:
            tokens.add(sequence)
    return tokens


def _evaluation_sort_key(item: _Evaluation) -> tuple[int, int, str]:
    return (-item.score, _TYPE_ORDER.get(item.capability.type, 99), item.capability.id)


def _rejected_sort_key(item: RejectedCandidate) -> tuple[int, str, str]:
    return (_TYPE_ORDER.get(item.type, 99), item.id, item.reason)
