from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from dataclasses import dataclass, replace
from pathlib import PurePosixPath
from typing import Any, Iterable

from .agent_identity import GENERIC_MCP, normalize_agent, runtime_agent
from .registry.models import Capability, VerifiedMaintainerCapability
from .aliases import normalize
from .semantic import (LocalEmbeddingProvider, GENERIC_PROFESSIONS, MODIFIERS, document, generic_request,
                       index_for, lexical_text, normalized_terms, purpose_statements, searchable_description)


MAX_WORKFLOWS = 1
MAX_EXPERTS = 1
MAX_SKILLS = 3
MAX_REJECTED_CANDIDATES = 20
MIN_MATCH_SCORE = 8

_TYPE_ORDER = {"workflow": 0, "expert": 1, "skill": 2, "recipe": 3}
_REVIEW_CHOICE_ADMISSION_KINDS = {"review_choice_v1", "review_choice_version_v1"}
_SUPPLIED_TEXT_ADMISSION_KINDS = _REVIEW_CHOICE_ADMISSION_KINDS | {"agent_review_v1"}
_SELECTION_LIMITS = {
    "workflow": MAX_WORKFLOWS,
    "expert": MAX_EXPERTS,
    "skill": MAX_SKILLS,
}
_FIELD_WEIGHTS = {
    "id": 6,
    "name": 6,
    "tags": 5,
    "purpose_role_context": 4,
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
_ENGLISH_FUNCTION_TOKENS = {
    "a", "an", "the", "of", "for", "to", "with", "and", "or", "in",
    "on", "at", "by", "from", "into", "as", "is", "are", "was", "were",
    "be", "been", "being", "do", "does", "did", "can", "could", "will",
    "would", "should", "this", "that", "these", "those", "it", "its",
}
_TASK_PHRASE_ALIASES = (
    ("去掉", "去除"),
    ("customer support", "customer service"),
    ("customer service", "customer support"),
)
_AI_WRITING_PATTERN_MARKER = "ai-writing-patterns"
_FEEDBACK_ANALYSIS_MARKER = "@user-feedback-analysis"
_ASCII_TOKEN = re.compile(r"[a-z0-9]+(?:[-_][a-z0-9]+)*", flags=re.IGNORECASE)
_CJK_SEQUENCE = re.compile(r"[\u3400-\u9fff]+")
_GENERIC_TASK_TOKENS = {
    "help", "handle", "manage", "need", "want", "please", "complete", "finish", "perform", "task", "tasks",
    "i", "me", "my", "mine", "you", "your", "yours", "we", "us", "our", "ours",
    "they", "them", "their", "theirs", "he", "him", "his", "she", "her", "hers",
    "myself", "yourself", "yourselves", "ourselves", "themselves", "himself", "herself", "itself",
    "only", "more", "less", "fewer", "most", "least", "than",
    "exactly", "approximately", "roughly", "nearly", "almost", "about", "around",
}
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
# These cannot establish relevance on their own. Field scoring still applies;
# managed sources score only evidence admitted by their declared purpose.
_CONTEXT_WEAK_TOKENS = _LOW_SIGNAL_TOKENS | _GENERIC_TASK_TOKENS | MODIFIERS | {
    "user", "users", "feedback", "english", "not", "analyze", "analyse", "analysis", "analyzing", "analysing",
    "prioritize", "prioritise", "prioritizing", "prioritising",
    "review", "reviewing", "reviewed", "give", "group", "groups", "grouping", "cluster", "clusters", "clustering",
    "remove", "去掉", "去除",
    "使用", "介绍", "数字", "文字", "中文", "产品", "项目", "目标", "说明",
    "获取", "当前", "流程", "首次",
    "use", "usage", "introduction", "intro", "number", "numbers", "text",
    "chinese", "product", "project", "target", "description", "acquisition",
    "current", "flow", "writing", "write", "plan", "first", "result", "results",
    "检查", "审查", "安全", "约束", "输出", "输入", "信息", "事实",
    "最小", "缺失", "区分", "修改", "要求", "实和", "息提", "和输", "和缺",
    "一致", "致性", "一致性",
    "整理", "问题", "概念", "自然", "梳理", "结构", "建议", "计划",
    "结果", "假设", "数据", "能力", "验证", "测试", "风险",
    "方案", "清单", "分析", "进行",
}
_FEEDBACK_WEAK_TOKENS = {"customer", "customers", "recurring", "theme", "themes"}
_CONTEXT_TAG_PREFIX = "context:"
_GENERIC_ACTIONS = {"创建", "新建", "一个", "一份", "新的", "制作", "编写"}

_WEAK_SIGNALS = normalized_terms(_CONTEXT_WEAK_TOKENS | _ENGLISH_FUNCTION_TOKENS | GENERIC_PROFESSIONS)

# Everyday phrasing can describe a task without words used in the source
# language. These patterns pair a bounded request with a declared purpose.
_MEETING_INPUT = re.compile(r"会议(?:纪要|记录|内容|转写|笔记)|会后记录|开会.{0,12}(?:聊|记录|内容|笔记)")
_MEETING_RECORDING = re.compile(r"会议的?录音|开会时?的?录音")
_MEETING_ACTION = re.compile(r"整理|理一理|梳理|总结|汇总|提取|提炼|分开写")
_DOCUMENT = r"(?:通知|公告|报告|邮件|信件|发言稿|新闻稿|演讲稿|会议纪要)"
_DOCUMENT_EDIT = re.compile(rf"润色[^,。;!?\n]{{0,14}}{_DOCUMENT}|{_DOCUMENT}[^,。;!?\n]{{0,14}}润色")
_PROSE_INPUT = re.compile(
    r"文稿|稿子|文章|草稿|原稿|稿件|发言稿|演讲稿|讲稿|致辞|致词|段落|(?:这|那|以下|下面)(?:一?[段份条篇])?"
    r"(?:内部)?(?:通知|话|文字|文本|文案|原文)|(?:把|将)通知")
_PROSE_ACTION = re.compile(
    r"润色|(?:说|改|写)(?:得|成)?(?:更|自然|顺|简洁|口语|像人|像.{0,6}聊天|接地气)|少点套话|口语化|像真人写|"
    r"(?:揉|顺|捋|修|改|写|换)(?:得|成)[^,;。!?\n]{0,24}(?:聊天|说话|口语|大白话|人话|自然|口吻|语气)")
_MACHINE_STYLE = r"(?:ai|机器(?:人)?|人工智能|模型)\s*(?:味[儿道]?|腔|感|(?:写作|写稿|生成)?的?痕迹)"
_HUMANIZE = re.compile(
    rf"(?:去(?:掉|除)?|清除|消除|减少|减轻|淡化|少点|别有|不要有)[^，,。！？;]{{0,10}}{_MACHINE_STYLE}|"
    rf"{_MACHINE_STYLE}[^，,。！？;]{{0,12}}(?:去掉|去除|消除|消掉|清理|删掉)|去\s*ai\s*化|"
    r"(?:别|不要|不想)(?:那么|太)?像\s*(?:ai|机器人|机器|人工智能)\s*写")
_SOURCE_LABEL = re.compile(r"(?:(?:原文|材料)(?:如下)?|记录如下)\s*[:：]")
_OTHER_MEETING_OUTPUT = re.compile(r"(?:整理|改写|做|写|生成|总结)(?:成|为)?(?:一份|一篇|个)?\s*(?:[周月季年]报|报告|简报|通知|邮件|ppt|幻灯片|演示文稿)")
_DEPLOY_TO = re.compile(r"部署[^,。;!?\n]{0,24}?(?:到|至)\s*([a-z][a-z0-9_-]{1,48})")
# Remove only the constraint and its object, not the editing request that may follow it.
_PROTECTED_FIELD = (r"(?:原来|原有|原文|文中|里面|所有|任何|核心|关键|具体|原|的){0,4}"
                    r"(?:数字|数据|数值|金额|日期|时间|比例|单位|图表|事实|结论|引文|人名|专有名词)")
_KEEP_FIELD = r"(?:别|不要|不用|无需|不必|不得|不能)(?:再|随便)?(?:修改|改写|改动|更改|调整|删除|删掉|改|删|动)"
_PROTECTED_EDIT = re.compile(rf"(?:请|也)?(?:{_KEEP_FIELD}\s*{_PROTECTED_FIELD}|{_PROTECTED_FIELD}\s*{_KEEP_FIELD})")
_CANCEL_EDIT = re.compile(
    r"(?:不要|不用|无需|不必|不想|不需要|(?<!特)别)(?:再|帮我|给我|做)?"
    r"(?:润色|改写|修改|改动|改成|顺成|揉成|捋成|改得|处理|去除|去掉)[^,;。!?\n]*")
_NEGATED_TEXT_CLAUSE = re.compile(
    r"(^|[,;.!?\n，。；！？])\s*(?:请|先|也|暂时)*(?:不(?:要|用|必|需要|再)|无需|别)\s*(?:再|重新)?"
    r"(?:整理|梳理|总结|汇总|提取|润色|改写|去除|去掉|消除|去\s*ai|翻译|审查|重构|调试|排查|发送|创建|分析)[^,;.!?\n，。；！？]*"
)
_SUPPLIED_TEXT_PURPOSES = {
    "personal perspective": re.compile(
        r"提炼.{0,10}人物|(?:提炼|蒸馏).{0,8}(?:人物|个人).{0,6}(?:思考|思维)|"
        r"distill (?:the )?thinking frameworks? from people", re.IGNORECASE),
    "academic editing": re.compile(
        r"^.{0,48}(?:(?:学术|论文).{0,16}(?:互译|翻译|润色)|academic (?:paper )?(?:translat|edit|polish))", re.IGNORECASE),
    "merge PDF": re.compile(r"^(?=.{0,180}pdf).{0,200}(?:合并|merge|combine)", re.IGNORECASE),
    "video summary": re.compile(
        r"^(?=.{0,120}(?:视频|video|youtube)).{0,120}(?:总结|摘要|summari[sz])", re.IGNORECASE),
    "book to skills": re.compile(
        r"(?:^.{0,12}书.{0,12}(?:蒸馏|提炼|拆解).{0,16}(?:技能|skills?)|"
        r"^distill (?:a )?books? into [^.!?]{0,60}\bskills?\b)", re.IGNORECASE),
    "meeting notes": re.compile(
        r"(?:^会议(?:纪要|记录|行动项).{0,12}(?:提取|整理|归纳)|"
        r"(?:提取|整理|总结|归纳).{0,12}会议(?:纪要|记录|行动项)|"
        r"^(?:extract\w*|summari[sz]\w*)\b[^.!?]{0,100}\b(?:meeting|transcripts?)\b|"
        r"\bmeeting (?:notes|minutes|transcripts?)\b[^.!?]{0,170}\b(?:extract|summari[sz]e)\b)",
        re.IGNORECASE,
    ),
    "prose editing": re.compile(
        r"(?:^(?:去除|消除|去掉).{0,16}(?:ai|机器).{0,6}(?:痕迹|腔|味)|"
        r"^(?:remove (?:signs of )?ai[- ](?:generated )?writing|(?:use when asked to )?humanize ai[- ]generated text)|"
        r"润色[^。]{0,32}(?:自然|表达|文字)|(?:自然|表达|文字)[^。]{0,32}润色|"
        r"\b(?:edit(?:ing)?|polish(?:ing)?|rewrit(?:e|ing))\b[^.!?]{0,40}\b(?:text|prose|copy)\b"
        r"[^.!?]{0,50}\b(?:natural|human-written|clarity)\b)",
        re.IGNORECASE,
    ),
}


def _supplied_text_purpose(request: str) -> str | None:
    if target := _DEPLOY_TO.search(request):
        return "deploy to " + target[1]
    if "pdf" in request and "合并" in request and not re.search(r"不.{0,3}合并|别合并", request):
        return "merge PDF"
    if "视频" in request and re.search(r"总结|摘要|概括", request) and "视频会议" not in request:
        return "video summary"
    make_skill = re.search(r"技能|\bskills?\b", request) and not re.search(r"不要|无需|不用|别再", request)
    if make_skill and re.search(r"拆书|(?:本书|书籍|书里|书中).{0,24}(?:拆|提炼|蒸馏|提取|变成|做成|转为)", request):
        return "book to skills"
    if (re.search(r"思维方式|思考方式|思维框架|思考框架|解决问题的思路", request)
            and (make_skill or re.search(r"蒸馏|提炼|提取", request))):
        return "personal perspective"
    if re.search(r"论文|学术", request) and re.search(r"润色|中式英语|chinglish|互译|翻成|翻译", request):
        return "academic editing"
    if ((_MEETING_INPUT.search(request) or _MEETING_RECORDING.search(request))
            and _MEETING_ACTION.search(request) and not _OTHER_MEETING_OUTPUT.search(request)):
        return "meeting notes"
    if ((_HUMANIZE.search(request) or _DOCUMENT_EDIT.search(request)
         or ((_PROSE_INPUT.search(request) or re.search(_MACHINE_STYLE, request)) and _PROSE_ACTION.search(request)))
            and not re.search(r"翻译|考试|论文|简历|广告|营销|解释|讨论|科普|原理|什么意思|"
                              r"(?:不要|不用|无需|(?<!特)别)[^,。;]{0,12}(?:润色|改写)|介绍.{0,10}去除", request)):
        return "prose editing"
    return None


def matches_declared_purpose(metadata: dict, description: str, purpose: str) -> bool:
    descriptions = metadata.get("purpose_descriptions", [description])
    roles = metadata.get("purpose_role_context", [])
    if purpose.startswith("deploy to "):
        return (purpose.removeprefix("deploy to ") in _tokenize(description)
                and re.search(r"部署|\bdeploy\w*", description, re.IGNORECASE) is not None)
    return any(isinstance(value, str) and _SUPPLIED_TEXT_PURPOSES[purpose].search(searchable_description(value[:800]))
               for group in (descriptions, roles) if isinstance(group, (list, tuple)) for value in group)


def matches_purpose_query(query: str, metadata: dict, description: str) -> bool:
    """Keyword search can suggest a purpose even if the request lacks an object."""
    purpose = "prose editing" if query == "润色" or re.fullmatch(_MACHINE_STYLE, query) else _supplied_text_purpose(query)
    return bool(purpose and matches_declared_purpose(metadata, description, purpose))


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
    score: int = 0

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
            "score": self.score,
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
    needs_clarification: bool = False
    suggestions: tuple[tuple[str, str], ...] = ()
    opted_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        rejected = [item.to_dict() for item in self.rejected]
        selected = [item.to_dict() for item in self.selected]
        ranks = {}
        for row in selected:
            kind = row["type"]
            ranks[kind] = ranks.get(kind, 0) + 1
            row["rank_in_type"] = ranks[kind]
        rejected_total = len(rejected) if self.rejected_total is None else self.rejected_total
        rejected_returned = len(rejected)
        return {
            "task_text": self.task_text,
            "agent": self.agent,
            "include_pilot": self.include_pilot,
            "selected": selected,
            **({"ranking": "分组顺序为 workflow、expert、skill。同类按匹配分降序，同分按 ID 排序。分数仅用于排序。"}
               if len(selected) > 1 else {}),
            "rejected": rejected,
            "rejected_summary": {
                "total": rejected_total,
                "returned": rejected_returned,
                "omitted": rejected_total - rejected_returned,
                "truncated": rejected_total > rejected_returned,
                "limit": MAX_REJECTED_CANDIDATES,
            },
            "missing": list(self.missing),
            **({"suggestions": [{"type": kind, "id": key} for kind, key in self.suggestions]}
               if self.suggestions else {}),
            **({"did_you_mean": [{"type": kind, "id": key, "reason": "similar eligible name"}
                                  for kind, key in self.suggestions]} if self.needs_clarification else {}),
        }


@dataclass(frozen=True)
class _Evaluation:
    capability: Capability
    score: int
    evidence: tuple[str, ...]
    reason: str | None = None
    purpose: str | None = None
    operation: int = -1
    specialist_margin: int = 0


_SELECTOR = re.compile(
    r"(?:(?P<negative>不要|不必|不需要|无需|禁止|(?<!特)别|不)\s*再?|^|(?<=[\s,;.!?。请先再也想我你烦接后便]))"
    r"(?:使用|调用|启用|选用|改用|用|让)\s*|(?P<negative_en>\b(?:don't|do not|never)\s+use\b)\s*|"
    r"请(?!用|调用|使用|让|帮)(?=[\u3400-\u9fff]{2,12}专家)|"
    r"^(?:please\s+)?use\s+(?=@)|"
    r"(?<![\w-])(?:use|using|invoke|run)\s+(?:(?:the\s+)?"
    r"(?=(?:(?!to\b)[\w@.-]+\s+){1,4}(?:tool|skill|workflow|expert)\b)|(?=[\w@.-]+\s+to\b))"
)
_TYPE_WORD = r"(技能|专家|工具|插件|工作流|(?:skill|expert|tool|workflow)(?![a-z0-9_-]))"
_NAME_END = re.compile(r"^[」』”’\"']?\s*" + _TYPE_WORD)
_KINDS = {"技能": "skill", "专家": "expert", "工具": "skill", "插件": "skill", "工作流": "workflow",
          "skill": "skill", "expert": "expert", "tool": "skill", "workflow": "workflow"}
_UNKNOWN_AT = re.compile(r"(?<![\w@.-])@([a-z0-9_-]+(?:\.[a-z0-9_-]+)*)")
_DEFINITION = re.compile(
    r"^(?:(?:我|我们|只|想|要|先|请问|请|了解|知道|问一下)*(?:什么是|什么叫)|"
    r"what (?:does|do) [^,;.!?\n]{1,160}\bmean\b)|(?:是|指)?什么意思[呢啊呀?。! ]*$"
)
_NO_CAPABILITIES = re.compile(
    r"(?:不要|不用|不必|不需要|无需|禁止|不得|请勿|别|不)\s*(?:再)?(?:调用|使用|启用|用|借助)\s*"
    r"(?:任何|任意|所有|一切)(?:一个|一种)?\s*(?:技能|工具|专家|能力|工作流|插件)|"
    r"\b(?:do not|don['’]t|never)\s+(?:invoke|use|call)\s+any\s+(?:skills?|tools?|experts?|workflows?|capabilit(?:y|ies))\b"
)
_COPY_OBJECT = r"(?:(?:这|该|下面这|以上这)(?:一)?(?:句(?:话|子)?|段(?:话|文字|文本)?|串(?:文字|字)?|行(?:字|文字)?))"
_COPY_BEFORE = re.compile(
    rf"(?:(?:原样|逐字|直接)?(?:照抄|抄录|抄写|复述)|(?:原样|逐字|直接)(?:输出|抄|引用))"
    rf"\s*(?:{_COPY_OBJECT}|下来|以下内容)?\s*[:：]?\s*$|\b(?:quote|repeat|copy)\s*$")
_COPY_AFTER = re.compile(
    rf"^\s*(?:{_COPY_OBJECT}\s*(?:不要改|别改)?\s*[,，]?\s*(?:给我|帮我|请)?)?(?:原样|逐字|照抄|复述|verbatim\b)")
_PASSIVE = re.compile(
    r"^(?:请|帮我|这次|今天|暂时|先|please\s+)*(?:怎么|如何|解释|介绍一下|不要|不用|不需要|无需|别"
    r"|(?:只是)?讨论|(?:我只?想)?了解.{1,32}(?:含义|意思)|.{0,10}《[^》]+》.{0,8}故事"
    r"|(?:do not|don't|never)\s+(?!(?:use|handle|manage|book|buy|reserve)\b)|explain (?:what|how)\b)|讨论如何|无需执行|只是个例句|no action needed|还没决定"
)
_NameKey = tuple[str, str]


def _declared_aliases(capability: Capability) -> set[str]:
    # A labeled, quoted trigger is a name hint, not an unconditional task instruction.
    aliases = set()
    for clause in re.findall(r"触发词\s*[:：]([^。；\n]{1,256})", capability.description):
        aliases.update(re.findall(r"「([\u3400-\u9fff]{2,16})」", clause))
    return aliases


def _name_index(capabilities: tuple[Capability, ...], aliases=(), documents=None):
    names: dict[str, set[_NameKey]] = {}
    triggers: dict[tuple[str, str], set[_NameKey]] = {}
    for item, doc in zip(capabilities, documents if documents is not None else map(document, capabilities)):
        key = (item.type, unicodedata.normalize("NFKC", item.id).lower())
        labels = [item.id, *doc.names]
        for alias in _declared_aliases(item):
            triggers.setdefault((alias, item.type), set()).add(key)
        for phrase in doc.triggers:
            if 1 < len(phrase) <= 64 and not phrase.startswith(_CONTEXT_TAG_PREFIX) and not generic_request(phrase):
                triggers.setdefault((normalize(phrase), item.type), set()).add(key)
        for label in labels:
            if isinstance(label, str) and 0 < len(label) <= 128:
                names.setdefault(unicodedata.normalize("NFKC", label).strip().lower(), set()).add(key)
    for label, kind, identifier in aliases:
        names.setdefault(label, set()).add((kind, identifier.lower()))
    return names, triggers


def _name_at(text: str, start: int, names, triggers):
    stop = min(start + 160, len(text))
    target = text[start:stop].lstrip("「『“‘\"'")
    for length in range(min(128, len(target)), 0, -1):
        name = target[:length]
        keys = names.get(name) or (names.get(name[1:]) if name.startswith("@") else None)
        rest = target[length:]
        typed = _NAME_END.match(rest)
        if typed:
            kind = _KINDS[typed[1]]
            keys = {key for key in keys or () if key[0] == kind} or triggers.get((name, kind))
            rest = rest[typed.end():]
        elif rest and not re.match(r"[:\s」』”’\"',;.!?。、]|帮我|帮忙|为我|来|处理|创作|创建|生成|整理|润色|做|把|将|或|和", rest):
            continue
        if keys:
            exact = {key for key in keys if key[1] == name}
            return name, exact or keys, stop - len(rest), _KINDS[typed[1]] if typed else None
    unknown = (re.match(r"(@[a-z0-9_-]+(?:\.[a-z0-9_-]+)*)", target)
               or re.match(r"(?:不存在的)?([^,;.!?。]{1,64}?)[」』”’\"']?\s*(?:" + _TYPE_WORD +
                           r"|(?=帮我|帮忙|为我|\bto\b))", target))
    if unknown:
        kind = _KINDS.get(unknown[2]) if unknown.lastindex == 2 else None
        return unknown[1].strip(), set(), stop - len(target) + unknown.end(), kind
    return None


def _named_operations(part: str, names, triggers):
    """Resolve direct names within one operation, before tokenizing the remaining text."""
    included, excluded, missing = set(), set(), []
    spans = []
    for match in _SELECTOR.finditer(part):
        if spans and match.start() < spans[-1][1]:
            continue
        negative = match["negative"] or match["negative_en"]
        start = match.end()
        while choice := _name_at(part, start, names, triggers):
            name, keys, end, kind = choice
            if negative:
                excluded.update(keys)
            elif len(keys) == 1:
                included.update(keys)
            elif keys or not generic_request(name):
                missing.append((name, kind, bool(keys)))
            spans.append((start, end))
            joiner = re.match(r"[」』”’\"']?\s*(?:、|或|和|与|\bor\b|\band\b)\s*", part[end:])
            if not joiner:
                break
            start = end + joiner.end()
    for start, end in reversed(spans):
        part = part[:start] + " " + part[end:]
    return part, included, excluded, missing


def search_references(query, candidates, aliases, documents):
    if not _SELECTOR.search(query):
        return set()
    capabilities = tuple(r.capability for r in candidates)
    text, quoted = _hide_task_material(query, capabilities)
    if text is None:
        return set()
    names, triggers = _name_index(capabilities, aliases, documents)
    _, requested, denied, _ = _named_operations(text, names, triggers)
    for marker, keys in quoted.items():
        if marker in text:
            requested.update(keys)
    return requested - denied


def _suggest_names(requests, evaluations, aliases):
    """Offer nearby eligible names for confirmation, never as execution targets."""
    if not requests:
        return ()
    allowed = {(item.capability.type, unicodedata.normalize("NFKC", item.capability.id).lower()): item.capability
               for item in evaluations if item.reason is None and item.capability.type in _SELECTION_LIMITS}
    names, triggers = _name_index(tuple(allowed.values()), (a for a in aliases if (a[1], a[2].lower()) in allowed))
    for (name, _), keys in triggers.items():
        names.setdefault(name, set()).update(keys)
    scores = {}
    for raw, kind, ambiguous in requests[:3]:
        query = raw.removeprefix("@")
        if len(query) < 2:
            continue
        for label, keys in names.items():
            if len(label) < 2 or abs(len(label) - len(query)) > 3:
                continue
            short = len(query) == 2 and _CJK_SEQUENCE.fullmatch(query)
            if short and (len(label) != 2 or label[0] != query[0]):
                continue
            ratio = SequenceMatcher(None, query, label).ratio()
            if ratio < (1 if ambiguous else 0.5 if short else 0.75):
                continue
            for key in keys:
                if raw.startswith("@") and label != key[1]:
                    continue
                if kind is None or key[0] == kind:
                    identity = key[0], allowed[key].id
                    scores[identity] = max(scores.get(identity, 0), ratio)
    return tuple(sorted(scores, key=lambda k: (-scores[k], k))[:3])


def _support_count(support):
    if not support.strong:
        return 0
    usable = [t for t in support.terms if t not in _WEAK_SIGNALS and
              (t.isascii() or len(t) < 3 or (t[:2] not in _WEAK_SIGNALS and t[-2:] not in _WEAK_SIGNALS))]
    return len(usable) if len(usable) >= 2 or set(usable).intersection(support.anchors) else 0


def _catalog_score(support, count):
    if count == 1:
        return 64
    return round((28 if support.title else 16) + min(100, 15 * support.weight))


def resolve_task(
    task_text: str,
    capabilities: Iterable[Capability],
    agent: str | None = None,
    *,
    include_pilot: bool = False,
    aliases: tuple[tuple[str, str, str], ...] = (),
    embedding_provider: LocalEmbeddingProvider | None = None,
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

    capabilities = tuple(capabilities)
    task_input, quoted_references = _hide_task_material(normalized_task.lower(), capabilities)
    if task_input is None:
        return CapabilityPlan(normalized_task, normalized_agent, (), (), (), include_pilot, opted_out=True)
    identifiers = sorted({unicodedata.normalize("NFKC", item.id).lower() for item in capabilities if item.id},
                         key=lambda value: (-len(value), value))
    identifier_pattern = "|".join(re.escape(value) for value in identifiers) or r"(?!)"
    literal_pattern = "|".join(re.escape(value) for value in identifiers if value.startswith('@')) or r"(?!)"
    index = index_for(capabilities)
    bare = task_input.rstrip(".。!? ").strip()
    typed = re.fullmatch(r"(.{1,64}?)\s*" + _TYPE_WORD, bare)
    label = normalize(typed[1] if typed else bare)
    # A standalone declared name may omit “use”. Do not turn ordinary action words into selectors.
    if (label not in _GENERIC_TASK_TOKENS and not generic_request(label)
            and (any(a == label for a, _, _ in aliases)
                 or any(label != normalize(capabilities[i].id) and label in map(normalize, index.documents[i].names)
                        for i in index.names.get(label, ()))
                 or (typed and label in index.names))):
        task_input = "用 " + task_input
    names, triggers = (_name_index(capabilities, aliases, index.documents)
                       if _SELECTOR.search(task_input) else ({}, {}))
    excluded = set()
    unresolved = []
    missing_selectors = []
    quoted_pattern = "|".join(re.escape(value) for value in quoted_references) or r"(?!)"
    reference_pattern = re.compile(
        rf"(?P<quoted>{quoted_pattern})|(?<![\w-])(?:"
        rf"(?P<literal>{literal_pattern})(?![\w-]|\.\w)|@(?P<id>{identifier_pattern})(?![\w-]|\.\w))")
    task_contexts = []
    requested = set()
    for part in _task_parts(task_input):
        part = _PROTECTED_EDIT.sub(" ", part).strip(" ,;。")
        part, cancelled = _CANCEL_EDIT.subn(" ", part)
        part = _NEGATED_TEXT_CLAUSE.sub(r"\1", part)
        # A later negative clause can omit the verb or use an unfamiliar one.
        part = re.sub(r"([,;。!?])\s*(?:请|先|也|暂时)*(?:不要|不用|不必|无需|别)"
                      r"(?!使用|用|调用|启用|选用|改用|让)[^,;。!?\n]*", r"\1", part)
        part = re.sub(r"(?<=[\u3400-\u9fff])(?:不用|不想|无需|不必|别再)"
                      r"(?!再?用|使用|调用|执行)[^,;。!?\n]*", " ", part)
        if _DEFINITION.search(part):
            continue
        part, references, denied, missing_names = _named_operations(part, names, triggers)
        excluded.update(denied)
        part, conflicts = index.channel_scope(part)
        for token in _UNKNOWN_AT.finditer(part):
            if token[0] not in identifiers and token[1] not in identifiers:
                missing_names.append((token[0], None, False))
        missing_selectors.extend(missing_names)
        unresolved.extend(("ambiguous" if ambiguous else "unknown") + " capability: " + name
                          for name, _, ambiguous in missing_names)
        named_only = bool(references or missing_names or part.startswith("@"))
        for match in reference_pattern.finditer(part):
            if match.group('quoted') is not None:
                references.update(quoted_references[match.group('quoted')])
            else:
                references.add((None, match.group('literal') or match.group('id')))
        requested.update(references)
        purpose = reference_pattern.sub(' ', part)
        purpose = re.sub(r"(?:现成|现有|已经写好|已写好)的?会议(?:纪要|记录)(?=\s*(?:发给|发送|转发))",
                         " ", purpose)
        if _PASSIVE.search(purpose) and not references and not (denied and re.search(r"[,。;]", purpose)):
            continue
        tokens = _task_tokens(purpose)
        if named_only:
            task_contexts.append((part, set(), set(), references, None, {}, set(), False, conflicts))
        else:
            intent = _supplied_text_purpose(purpose)
            if (intent == "meeting notes" and _MEETING_RECORDING.search(purpose)
                    and not re.search(r"转写稿|转录稿|文字版|文字记录|逐字稿|已转写|已转录", purpose)):
                unresolved.append("整理会议录音需要文字材料，请先提供转写稿或确认转写方式。")
            weak = generic_request(purpose)
            matches, goals = index.match(purpose, None if weak else embedding_provider)
            # Literal style descriptions survive negation. They cannot request an edit on their own.
            if not references and goals <= {"prose editing"}:
                diagnosis = re.search(_MACHINE_STYLE, purpose)
                if (cancelled and (diagnosis or _PROSE_INPUT.search(purpose) or _PROSE_ACTION.search(purpose))
                        or diagnosis and not goals and not intent):
                    continue
            if (_FEEDBACK_ANALYSIS_MARKER not in tokens and "feedback analysis" in goals
                    and not re.search(r"按[^,。]{1,12}主题[^,。]{0,6}(?:归类|分类|聚类)", purpose)):
                goals.remove("feedback analysis")
            task_contexts.append((part, tokens, tokens | ({"小红书"} if "小红书" in purpose else set()),
                                  references, intent, matches, goals, weak and not goals, conflicts))
    context_tokens = set().union(*(ctx[2] for ctx in task_contexts))
    evaluations: list[_Evaluation] = []
    for pos, capability in enumerate(capabilities):
        identifier = unicodedata.normalize("NFKC", capability.id).lower()
        if (capability.type, identifier) in excluded:
            continue
        score, evidence, matched_context = 0, (), context_tokens
        matched_purpose = None
        rejected_reason = None
        operation = -1
        best_margin = 0
        for op, (part, tokens, context, references, purpose, hits, goals, generic, conflicts) in enumerate(task_contexts):
            explicit = (None, identifier) in references or (capability.type, identifier) in references
            if not explicit and (not tokens or pos in conflicts):
                continue
            hit = hits.get(pos)
            supported = _support_count(hit.support) if hit else 0
            specialist = supported >= 2 and hit.support.title and (
                hit.support.weight >= 3 or bool(hit.support.anchors))
            if (not explicit and not supported and not capability.tags and not any(index.documents[pos].descriptions)
                    and not (hit and hit.exact)):
                continue
            if not explicit and generic and not supported:
                if hit:
                    rejected_reason = "generic_only"
                continue
            # An explicit selector contributes tokens only to its referenced identity.
            candidate_tokens = tokens | ({identifier} | _tokenize(identifier) if explicit else set())
            candidate_context = context | candidate_tokens | ({"小红书"} if explicit and "小红书" in identifier else set())
            implicit_id = (not explicit and identifier == _FEEDBACK_ANALYSIS_MARKER
                            and not re.search(r"(?<![\w-])@user-feedback-analysis(?![\w-])", part))
            # shortcut: generic-word IDs need @, quoted references, or a standalone selector; extend with scope cases.
            if identifier in _CONTEXT_WEAK_TOKENS:
                implicit_id = not (explicit or re.search(
                    rf"\b(?:use|using|via|with)\s+{re.escape(identifier)}\s*(?=$|[,;.!?])", part))
            scoped = (purpose is not None and not explicit and identifier not in tokens
                      and capability.source_metadata.get("admission_kind") in _SUPPLIED_TEXT_ADMISSION_KINDS)
            compatible = scoped and matches_declared_purpose(capability.source_metadata, capability.description, purpose)
            if scoped and hit and hit.support.weight >= 1.15 and not compatible and not purpose.startswith("deploy to "):
                compatible = hit.support.covers_purpose(purpose)
            if "academic translation" in goals and purpose == "academic editing":
                compatible = "academic translation" in index.purposes[pos]
            semantic = hit and (hit.intent in goals or hit.platform or (hit.external >= .84 and not goals)
                                or (hit.named and not scoped and not implicit_id))
            declared = (hit and hit.exact and not implicit_id and not goals and not scoped
                        and any(t not in _CONTEXT_WEAK_TOKENS for t in hit.evidence))
            if not explicit and purpose and purpose.startswith("deploy to ") and not compatible and scoped:
                rejected_reason = "intent_mismatch" if hit else None
                continue
            if (not explicit and not supported and not semantic and not compatible and hit and not hit.exact
                    and len(hit.evidence) == 1 and _CJK_SEQUENCE.fullmatch(hit.evidence[0])
                    and hit.support.coverage <= 2 and len(part.strip()) >= 7
                    and identifier not in tokens and not purpose):
                rejected_reason = "insufficient_context"
                continue
            if (not explicit and hit and not (semantic or compatible or supported or hit.exact or hit.evidence)
                    and identifier not in tokens):
                rejected_reason = "generic_only"
                continue
            if not explicit and scoped and not compatible and not semantic:
                if hit and hit.evidence:
                    rejected_reason = "intent_mismatch"
                continue
            # A verified purpose with no indexed overlap cannot win on body boilerplate.
            if (not explicit and not hit and not compatible
                    and capability.source_metadata.get("admission_kind") in _REVIEW_CHOICE_ADMISSION_KINDS
                    and not {_FEEDBACK_ANALYSIS_MARKER, _AI_WRITING_PATTERN_MARKER}.intersection(tokens)
                    and not any(phrase in part for phrase, _ in _TASK_PHRASE_ALIASES)):
                continue
            lexical, candidate_evidence = _match(capability, candidate_tokens, implicit_id)
            if explicit:
                candidate_score = 1000 + min(lexical, 100)
                candidate_evidence = (*candidate_evidence, "explicit capability reference")
            else:
                if not _anchors_allow(capability, candidate_context):
                    rejected_reason = "missing_context"
                    continue
                # An exact operation still constrains the object. Incidental goals
                # need not veto independently corroborated catalog evidence.
                field_score = _catalog_score(hit.support, supported) if supported else 0
                if goals and not semantic and not compatible and not specialist:
                    field_score = 0
                if semantic or compatible or declared:
                    focus = max(50 * hit.focused, 60 * hit.platform, 90 * hit.named) if semantic else 0
                    candidate_score = (50 if semantic else 32) + min(lexical, 20) + focus
                    if declared:
                        candidate_evidence = (*candidate_evidence, "exact catalog field")
                    if compatible:
                        candidate_evidence = (*candidate_evidence, f"matched declared purpose: {purpose}")
                else:
                    candidate_score = lexical if lexical and _has_task_context(
                        capability, candidate_context, implicit_id) else 0
                    if (goals and not field_score and _FEEDBACK_ANALYSIS_MARKER not in tokens
                            and index.purposes[pos].isdisjoint(goals) and (
                                index.purposes[pos] or (hit and len(hit.evidence) < 2 and identifier not in tokens))):
                        rejected_reason = "intent_mismatch"
                        continue
                candidate_score = max(candidate_score, field_score)
                if not candidate_score:
                    continue
                if hit:
                    candidate_score += hit.bonus() if candidate_score >= MIN_MATCH_SCORE else 0
                    candidate_evidence = (*candidate_evidence, *hit.reasons())
            if candidate_score > score:
                score, evidence, matched_context = candidate_score, candidate_evidence, candidate_context
                operation = op
                # Moderate title evidence affects ranking only after intent and context checks.
                best_margin = 0
                if not explicit and supported >= 2 and hit.support.title:
                    if specialist:
                        best_margin = 20
                    elif hit.support.weight >= 2 and score >= 75:
                        best_margin = 22
                matched_purpose = None if explicit else (purpose if scoped else None)
                if hit and not explicit and (hit.intent in goals or hit.platform or hit.named):
                    matched_purpose = hit.intent or ("catalog name" if hit.named else "requested platform")
        reason = _eligibility_reason(
            capability,
            normalized_agent,
            task_tokens=matched_context,
            include_pilot=include_pilot,
        )
        if not score and rejected_reason:
            score, reason = 1, reason or rejected_reason
        evaluations.append(_Evaluation(capability, score, evidence, reason, matched_purpose, operation,
                                       best_margin))

    eligible_by_type = {kind: [] for kind in _SELECTION_LIMITS}
    winners = {}
    cutoffs = {}
    methods = {(v.operation, v.purpose) for v in evaluations
               if v.capability.type == "skill" and v.reason is None and v.score >= MIN_MATCH_SCORE
               and v.purpose in {"prose editing", "personal perspective"}}
    for item in evaluations:
        if item.capability.type == "expert" and (item.operation, item.purpose) in methods:
            continue
        if item.specialist_margin and item.reason is None and item.capability.type in eligible_by_type:
            cutoffs[item.operation] = max(cutoffs.get(item.operation, 0), item.score - item.specialist_margin)
        if (item.reason is None and item.capability.type in eligible_by_type and 64 <= item.score < 1000
                and item.operation >= 0):
            # Pure lexical scores are comparable only inside a capability type.
            key = (item.operation, None if item.purpose else item.capability.type)
            winners[key] = max(item.score, winners.get(key, 0))
    for pos, item in enumerate(evaluations):
        if item.reason is None and item.score >= MIN_MATCH_SCORE and item.capability.type in eligible_by_type:
            # Compare within the same operation before grouping by type. Never drop a second request.
            best = max(winners.get((item.operation, kind), 0) for kind in (None, item.capability.type))
            # Compare clear specialists across types only within the same operation.
            margin = 24 if item.specialist_margin and not item.purpose else 12
            if (item.score + margin < best or
                    (not item.specialist_margin and item.score <= cutoffs.get(item.operation, 0))):
                evaluations[pos] = replace(item, reason="stronger_purpose")
            else:
                eligible_by_type[item.capability.type].append(item)
    for group in eligible_by_type.values():
        group.sort(key=_evaluation_sort_key)

    # Prefer an equally specific method to a duplicate advisory role in the same operation.
    # Explicit targets have no inferred purpose, and retain their original type.
    offered = eligible_by_type["skill"][:MAX_SKILLS]
    eligible_by_type["expert"] = [
        expert for expert in eligible_by_type["expert"]
        if not any(method.operation == expert.operation and method.purpose == expert.purpose
                   and method.purpose and (method.purpose in {"prose editing", "personal perspective"}
                                          or method.score >= expert.score - 5)
                   for method in offered)
    ]

    selected_evaluations: list[_Evaluation] = []
    rejected: list[RejectedCandidate] = []
    for capability_type, eligible in eligible_by_type.items():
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
            score=item.score,
        )
        for item in selected_evaluations
    )
    if not selected and not unresolved and re.fullmatch(r"[\u3400-\u9fff]{2,8}", normalized_task):
        # A short keyword may name more than one purpose. No binding or read step is issued.
        choices = sorted({f"{item.capability.type}/{item.capability.id}" for item in evaluations
                          if item.reason is None and item.capability.type in _SELECTION_LIMITS
                          and normalized_task in item.capability.description})
        if len(choices) > 1 and normalized_task not in _CONTEXT_WEAK_TOKENS | _GENERIC_ACTIONS:
            unresolved.append(f"请明确“{normalized_task}”的用途。相关候选有 " + "、".join(choices[:3]))
    for kind, identifier in sorted(requested, key=str):
        if not any((kind is None or item.type == kind) and item.id.lower() == identifier for item in selected):
            unresolved.append("unavailable capability: " + identifier)
    missing = tuple(dict.fromkeys(unresolved)) or (() if selected else ("no eligible capability matched task",))
    return CapabilityPlan(
        task_text=normalized_task,
        agent=normalized_agent,
        include_pilot=include_pilot,
        selected=selected,
        rejected=tuple(rejected),
        missing=missing,
        rejected_total=rejected_total,
        needs_clarification=bool(unresolved),
        suggestions=_suggest_names(missing_selectors, evaluations, aliases),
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
    if (capability.trust_level not in {"reviewed", "trusted"}
            and not _is_confirmed_review_choice_version(capability)):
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


def _context_weak_tokens(task_tokens: set[str]) -> set[str]:
    feedback_translation = bool({"feedback", "comment", "comments"} & task_tokens) and any(
        token.startswith("translat") for token in task_tokens
    )
    return _CONTEXT_WEAK_TOKENS | (
        _FEEDBACK_WEAK_TOKENS if _FEEDBACK_ANALYSIS_MARKER in task_tokens or feedback_translation else set()
    )


def _has_english_context_support(value_tokens: set[str], task_tokens: set[str], source_text: str) -> bool:
    """Corroborate English overlaps when a task supplies multiple domain cues."""

    if {_FEEDBACK_ANALYSIS_MARKER, _AI_WRITING_PATTERN_MARKER} & value_tokens & task_tokens:
        return True
    task_words = _singularize_english_tokens({token for token in task_tokens if token.isascii()})
    value_words = _singularize_english_tokens({token for token in value_tokens if token.isascii()})
    domain_words = task_words - _context_weak_tokens(task_tokens) - _ENGLISH_FUNCTION_TOKENS
    acronyms = {term.lower() for term in re.findall(r"\b[A-Z][A-Z0-9]{1,4}\b", source_text)}
    if domain_words & value_words & acronyms:
        return True
    supporting_words = (task_words & value_words) - _LOW_SIGNAL_TOKENS - _ENGLISH_FUNCTION_TOKENS - _GENERIC_TASK_TOKENS
    return len(supporting_words) >= min(2, len(domain_words))


def _has_task_context(capability: Capability, task_tokens: set[str], implicit_id: bool) -> bool:
    """Require a descriptive cue, not body boilerplate or an ID fragment."""

    if not implicit_id and capability.id.lower() in task_tokens:
        return True
    weak_tokens = _context_weak_tokens(task_tokens)
    declared_match = _declared_purpose_match(capability, task_tokens, implicit_id)
    if declared_match is not None:
        matches, compact = declared_match
        if not matches and not compact:
            return False
    else:
        # A trailing boundary/checklist clause does not define the task domain
        # (e.g. ecommerce copy includes an advertising check, not ad strategy).
        description = re.split(r"[;；]|[，,]\s*(?:并|不|本版本)", capability.description, maxsplit=1)[0]
        description_tokens = _tokenize(description)
        context_texts = [description, *capability.tags]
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
        purpose_roles = capability.source_metadata.get("purpose_role_context")
        if isinstance(purpose_roles, (list, tuple)) and all(isinstance(role, str) for role in purpose_roles):
            context_texts.extend(purpose_roles)
            role_tokens: set[str] = set()
            for role in purpose_roles:
                role_tokens.update(_profession_context_tokens(role))
            role_tokens.difference_update(weak_tokens | _ENGLISH_FUNCTION_TOKENS)
            role_tokens = {token for token in role_tokens if not _is_single_cjk_token(token)}
            context_tokens.update(role_tokens)
        context_matches = {
            token for token in task_tokens & context_tokens
            if token not in (weak_tokens | _ENGLISH_FUNCTION_TOKENS)
            and not _is_single_cjk_token(token)
            and not (_CJK_SEQUENCE.fullmatch(token) and
                     (token[0] in "的和与及为把给用从对按先再" or token[-1] in "的和与及为把给用从对按先再"))
        }
        has_context = bool(context_matches)
        if has_context and not any(_CJK_SEQUENCE.fullmatch(token) for token in context_matches):
            has_context = _has_english_context_support(context_tokens, task_tokens, " ".join(context_texts))
        if (not has_context and _is_formal_asset(capability)
                and capability.trust_level in {"reviewed", "trusted"}
                and capability.source_metadata.get("admission_kind") not in _REVIEW_CHOICE_ADMISSION_KINDS):
            weak_tag_matches = {
                frozenset(tag_tokens)
                for tag in capability.tags
                if (tag_tokens := _context_anchor_tokens(tag))
                and tag_tokens & _CONTEXT_WEAK_TOKENS
                and tag_tokens - _GENERIC_TASK_TOKENS - _ENGLISH_FUNCTION_TOKENS
                and tag_tokens <= task_tokens
            }
            has_context = len(weak_tag_matches) >= 2
        if not has_context and not _has_compact_purpose_overlap(capability.description, task_tokens):
            return False

    return _anchors_allow(capability, task_tokens)


def _anchors_allow(capability, task_tokens):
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

    purpose_evidence = capability.source_metadata.get("purpose_evidence")
    declared_purpose = (
        capability.source_metadata.get("admission_kind") in _REVIEW_CHOICE_ADMISSION_KINDS
        and isinstance(purpose_evidence, dict)
        and isinstance(purpose_evidence.get("fields"), list)
        and bool(purpose_evidence["fields"])
    )
    anchors = None if declared_purpose else _CONTEXT_ANCHORS.get(f"{capability.type}:{capability.id}")
    if anchors is None and not declared_purpose:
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
    if isinstance(capability, VerifiedMaintainerCapability):
        return True  # In-memory verified snapshot; serialized source flags cannot confer this type.
    parts = PurePosixPath(capability.asset_path.replace("\\", "/")).parts
    return bool(parts) and parts[0] == "library"


def _is_confirmed_review_choice_version(capability: Capability) -> bool:
    """Admit only a freshly revalidated, confirmed V2 guidance snapshot."""

    metadata = capability.source_metadata
    manifest_digest = metadata.get("manifest_digest")
    return (
        isinstance(capability, VerifiedMaintainerCapability)
        and capability.trust_level == "user_selected_unreviewed"
        and metadata.get("admission_kind") == "review_choice_version_v1"
        and metadata.get("version_review_status") == "unreviewed"
        and metadata.get("old_review_inherited") is False
        and isinstance(manifest_digest, str)
        and len(manifest_digest) == 64
        and all(character in "0123456789abcdef" for character in manifest_digest)
        and capability.source_id == manifest_digest
    )


def _match(capability: Capability, task_tokens: set[str], implicit_id: bool) -> tuple[int, tuple[str, ...]]:
    declared_match = _declared_purpose_match(capability, task_tokens, implicit_id)
    if declared_match is not None and not declared_match[0]:
        return (MIN_MATCH_SCORE, ("matched compact purpose description",)) if declared_match[1] else (0, ())
    role_values = capability.source_metadata.get("purpose_role_context")
    role_tokens = (
        set().union(*(_profession_context_tokens(role) for role in role_values))
        if isinstance(role_values, (list, tuple)) and all(isinstance(role, str) for role in role_values)
        else set()
    )
    fields = (
        ("id", capability.id),
        ("name", capability.name),
        ("tags", " ".join(capability.tags)),
        ("purpose_role_context", " ".join(sorted(role_tokens))),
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
                if not _is_single_cjk_token(token)
                and token not in (_LOW_SIGNAL_TOKENS | _ENGLISH_FUNCTION_TOKENS)
                and not (field_name == "id" and token == _FEEDBACK_ANALYSIS_MARKER)
                and (declared_match is None or token in declared_match[0])
            ),
            key=lambda token: (-len(token), token),
        )
        if not matches:
            continue
        bounded_matches = matches[:8]
        field_score = sum(2 if len(token) > 1 else 1 for token in bounded_matches)
        field_weight = _FIELD_WEIGHTS[field_name]
        purpose_evidence = capability.source_metadata.get("purpose_evidence")
        if (
            field_name == "description"
            and capability.source_metadata.get("admission_kind") in _REVIEW_CHOICE_ADMISSION_KINDS
            and isinstance(purpose_evidence, dict)
            and isinstance(purpose_evidence.get("fields"), list)
            and bool(purpose_evidence["fields"])
        ):
            # Explicit, source-backed purpose descriptions carry more weight
            # than generic body guidance, while remaining evidence-based.
            field_weight *= 2
        score += field_weight * field_score
        evidence.append(f"matched {field_name}: {', '.join(bounded_matches)}")
    return score, tuple(evidence)


def _declared_purpose_match(capability: Capability, task_tokens: set[str], implicit_id: bool) -> tuple[set[str], bool] | None:
    """Use the best declared purpose segment for both admission and scoring."""

    if (capability.source_metadata.get("admission_kind") not in _REVIEW_CHOICE_ADMISSION_KINDS
            or (not implicit_id and capability.id.lower() in task_tokens)):
        return None
    descriptions = capability.source_metadata.get("purpose_descriptions", [capability.description])
    if not isinstance(descriptions, (list, tuple)) or not all(isinstance(value, str) for value in descriptions):
        return set(), False
    matches = set()
    compact = False
    for description in descriptions:
        for primary in purpose_statements(searchable_description(description)):
            candidate = _purpose_segment_matches(primary, task_tokens, leading_purpose=True)
            if len(candidate) > len(matches):
                matches = candidate
            compact = compact or _has_compact_purpose_overlap(primary, task_tokens)
    roles = capability.source_metadata.get("purpose_role_context", [])
    if isinstance(roles, (list, tuple)) and all(isinstance(value, str) for value in roles):
        for role in roles:
            matches.update(_purpose_segment_matches(" ".join(_profession_context_tokens(role)), task_tokens))
    for trigger in capability.tags:
        tokens = _context_anchor_tokens(trigger)
        if tokens and tokens <= task_tokens:
            matches.update(_purpose_segment_matches(trigger, task_tokens, explicit=True))
    if len(matches) == 1 and matches <= _declared_aliases(capability):
        return set(), False
    return matches, compact


def _purpose_segment_matches(value: str, task_tokens: set[str], *, explicit: bool = False,
                             leading_purpose: bool = False) -> set[str]:
    if leading_purpose and not {"可追", "追溯"} <= task_tokens:
        value = re.sub(r"^\s*可追溯的?", "", value, count=1)
    weak_tokens = _context_weak_tokens(task_tokens)
    value_tokens = _tokenize(value)
    matches = {
        token for token in value_tokens & task_tokens
        if token not in (weak_tokens | _ENGLISH_FUNCTION_TOKENS)
        and not _is_single_cjk_token(token)
        and not (_CJK_SEQUENCE.fullmatch(token) and
                 (token[0] in "的和与及为把给用从对按先再" or token[-1] in "的和与及为把给用从对按先再"))
    }
    if explicit:
        return matches
    if matches <= _GENERIC_ACTIONS:
        return set()
    if any(not _CJK_SEQUENCE.fullmatch(token) for token in matches):
        if _has_english_context_support(value_tokens, task_tokens, value):
            return matches
        matches = {token for token in matches if _CJK_SEQUENCE.fullmatch(token)}
    # A lone overlapping CJK pair may straddle two unrelated words.
    pattern = "|".join(re.escape(token) for token in sorted(matches, key=lambda token: (-len(token), token)))
    distinct = {match.group(0) for match in re.finditer(pattern, value)} if pattern else set()
    return matches if (len(distinct) >= 2 or any(len(token) >= 4 for token in distinct)
                       or (leading_purpose and any(value.lstrip().startswith(token) for token in distinct))) else set()


def _is_single_cjk_token(token: str) -> bool:
    return len(token) == 1 and bool(_CJK_SEQUENCE.fullmatch(token))


def _profession_context_tokens(value: str) -> set[str]:
    """Remove generic job-title words before CJK tokenization splits them."""

    normalized = unicodedata.normalize("NFKC", value).lower()
    for term in sorted(GENERIC_PROFESSIONS, key=len, reverse=True):
        if term.isascii():
            normalized = re.sub(
                rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", " ", normalized
            )
        else:
            normalized = normalized.replace(term, " ")
    return _tokenize(normalized)


def _has_compact_purpose_overlap(description: str, task_tokens: set[str]) -> bool:
    """Allow a short explicit purpose phrase to establish context conservatively."""

    phrase = re.split(r"[.!?。；;：:，,\n]", description, maxsplit=1)[0].strip()
    if not phrase:
        return False
    phrase_tokens = {
        token for token in _singularize_english_tokens(_tokenize(phrase))
        if not _CJK_SEQUENCE.fullmatch(token)
    }
    task_content_tokens = {
        token for token in _singularize_english_tokens(task_tokens)
        if not _CJK_SEQUENCE.fullmatch(token)
    }
    phrase_tokens.difference_update(_LOW_SIGNAL_TOKENS | _ENGLISH_FUNCTION_TOKENS | _GENERIC_TASK_TOKENS)
    task_content_tokens.difference_update(_LOW_SIGNAL_TOKENS | _ENGLISH_FUNCTION_TOKENS | _GENERIC_TASK_TOKENS)
    phrase_cjk_pairs = _nonoverlapping_cjk_pairs(phrase)
    matched_cjk_pairs = phrase_cjk_pairs & task_tokens
    overlap = len(phrase_tokens & task_content_tokens) + len(matched_cjk_pairs)
    phrase_token_count = len(phrase_tokens) + len(phrase_cjk_pairs)
    # Three terms avoid one/two-word collisions; 60% keeps this fallback
    # limited to a task that substantially describes the compact purpose phrase.
    return overlap >= 3 and overlap / phrase_token_count >= 0.6


def _singularize_english_tokens(tokens: set[str]) -> set[str]:
    return {
        token[:-1]
        if token.isascii() and token.endswith("s") and len(token) > 4
        and not token.endswith(("ss", "is", "us"))
        else token
        for token in tokens
    }


def _nonoverlapping_cjk_pairs(text: str) -> set[str]:
    """Return distinct non-overlapping CJK pairs, counting each term once."""

    return {
        match.group(0)[index : index + 2]
        for match in _CJK_SEQUENCE.finditer(text)
        for index in range(0, len(match.group(0)) - 1, 2)
    }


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
    feedback_actions = r"分析|归类|分类|归纳|汇总|总结|提炼|洞察|优先级|研究"
    # shortcut: broader intent and references can be missed, upgrade with validated intent matching.
    correction = re.search(r"(?:但是|但|不过)(?:本次|这次|现在)?(?:只|仅)(?:需要|需|要|做)?(?=翻译|译成)", normalized)
    intent = normalized[correction.start():] if correction else normalized
    clauses = [re.sub(rf"(?:不要|不需要|不用|无需|不必|禁止|别|不)(?:再|去)?(?:做|进行)?\s*"
                      rf"(?:(?:{feedback_actions})[、和与及或\s]*|"
                      rf"对?(?:用户|客户)(?:的)?(?:反馈|意见)(?:做|进行)?(?:{feedback_actions}))+", "", clause)
               for clause in re.split(r"[，,。.!！?？;；\n]", intent)]
    for clause in clauses:
        if (re.search(r"(?:用户|客户)(?:的)?(?:反馈|意见)|"
                      r"\b(?:users?|customers?)[\s-]+(?:feedback|comments?)\b|"
                      r"\b(?:feedback|comments?)\s+from\s+(?:users?|customers?)\b", clause)
                and re.search(rf"{feedback_actions}|\b(?:analy[sz]\w*|synthesi[sz]\w*|"
                              r"categori[sz]\w*|summari[sz]\w*|prioriti[sz]\w*|group\w*|cluster\w*)\b", clause)):
            tokens.add(_FEEDBACK_ANALYSIS_MARKER)
            break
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
    if (
        re.search(r"ai\s+writing\s+patterns", normalized)
        or re.search(r"ai\s*写作痕迹", normalized)
        or re.search(r"ai\s*腔", normalized)
    ):
        tokens.add(_AI_WRITING_PATTERN_MARKER)
    return tokens


def _strip_task_recipients(text: str, actions: str) -> str:
    def keep_operation(match: re.Match[str]) -> str:
        words = _ASCII_TOKEN.findall(match.group('object'))
        generic_outputs = {"guide", "guides", "manual", "manuals", "workflow", "workflows", "plan", "plans",
                           "report", "reports", "instructions", "training", "documentation", "handbook", "template", "templates"}
        if (not words or words[-1] in generic_outputs
                or re.search(r"\b(?:a|an|the|my|your|our|this|that)\s+$", text[:match.start('core')])
                or len(set(words) - _ENGLISH_FUNCTION_TOKENS - _CONTEXT_WEAK_TOKENS) < 2):
            return match.group(0)
        return match.group('core')

    # shortcut: English team recipients only; extend when other recipient forms have public regression cases.
    return re.sub(rf"(?P<core>\b(?:{actions})\b\s+(?P<object>(?:(?!\bfor\b)[^,;.!?\n])+?))\s+for\s+"
                  r"(?:(?!\b(?:and|but|however|then|instead)\b)[^,;.!?\n])*?"
                  r"\b(?:teams?|departments?|colleagues|coworkers|staff|employees)\b", keep_operation, text)


def _hide_task_material(text: str, capabilities: tuple[Capability, ...]) -> tuple[str | None, dict[str, set[_NameKey]]]:
    """Return visible instructions and selectors, or None for an explicit opt-out."""
    # shortcut: explicit text-transform heads only; extend with public cases for other quoted-input operations.
    references = {}
    prefix = '\0ach-reference:'
    # Private markers must not collide with task text or capability identities.
    while prefix in text or any(prefix in unicodedata.normalize('NFKC', value).lower()
                                for item in capabilities for value in (item.id, item.name)):
        prefix = '\0' + prefix
    quoted = re.compile(r'"(?:\\.|[^"\\])*"|(?<![a-z0-9_])\'(?:\\.|[^\'\\])*\'(?![a-z0-9_])|“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|```[\s\S]*?```|`[^`]+`')
    outer = quoted.sub(lambda match: ' ' * len(match.group(0)), text)
    # shortcut: explicit labels outside quotes delimit the request, extend with concrete host cases.
    label = _SOURCE_LABEL.search(outer)
    if label:
        text = text[:label.start()]
        outer = outer[:label.start()]
    # A universal opt-out outranks selectors, even across operation boundaries.
    if _NO_CAPABILITIES.search(outer):
        return None, {}
    heads = re.compile(r"(?:^|[,;.!?\n。；！？]|\band\s+)\s*"
                       r"(?:(?:please|just|first|then|next|do not|don't|never)\s+|help\s+me\s+|(?:请|先|再|然后|只|仅|帮我|把|将)\s*)*"
                       r"(?P<action>(?:translate|rewrite|polish|format|proofread|summarize|analyze|review|check|"
                       r"book|buy|reserve|create|make|generate|build|prepare|handle|manage|write)\b|"
                       r"翻译|改写|润色|格式化|总结|分析|审查|整理|预订|购买)")

    def replace_material(match: re.Match[str]) -> str:
        delimiter_size = 3 if match.group(0).startswith('```') else 1
        identifier = match.group(0)[delimiter_size:-delimiter_size].strip()
        preceding = text[:match.start()]
        if _COPY_BEFORE.search(preceding) or _COPY_AFTER.match(text[match.end():]):
            return ' '
        if re.search(r"\b(?:don't|do not|never)\s+use\s+$", preceding):
            return identifier
        if re.search(r"\b(?:use|using|via|with)\s+$", preceding):
            matches = {(item.type, unicodedata.normalize("NFKC", item.id).lower()) for item in capabilities if identifier in {
                unicodedata.normalize("NFKC", item.id).lower(),
                unicodedata.normalize("NFKC", item.name).lower(),
            }}
            literal_ids = {(kind, item_id) for kind, item_id in matches if item_id == identifier}
            if literal_ids or len(matches) == 1:
                marker = f'{prefix}{len(references)}\0'
                references[marker] = literal_ids or matches
                return marker
            if matches:
                return identifier
        if (re.search(r"这(?:段|句|行)(?:文字|话)?[^,;。!?\n]{0,10}[:：]?\s*$", preceding)
                and re.search(r"错别字|标点|字数|拼写|语病", outer)):
            return ' '
        operations = list(heads.finditer(outer, 0, match.start()))
        if re.match(r"\s*(?:[一二三四五六七八九十\d]+个字)?(?:原样|照抄).{0,12}文件名", text[match.end():]):
            return ' '
        if re.search(r"(?:翻译|译成|改写|润色)[^,;。！？\n]{0,24}[:：]\s*$", outer[:match.start()]):
            return ' '
        if operations and operations[-1].group('action') in {
            'translate', 'rewrite', 'polish', 'format', 'proofread', '翻译', '改写', '润色', '格式化',
        }:
            return ' '
        return match.group(0)

    return quoted.sub(replace_material, text), references


def _resolve_task_references(text: str) -> str:
    # shortcut: one explicit prior object only; extend beyond leading pronouns with public ambiguity cases.
    english_actions = (r"translate|summarize|analyse|analyze|synthesize|categorize|prioritize|review|check|extract|organize|collect|"
                       r"format|rewrite|polish|create|make|generate|build|prepare|handle|manage|book|buy|reserve")
    english_head = rf"(?:(?:please|first|then|next|and|just)\s+)*(?:{english_actions})\s+"
    parts = re.split(rf"([,;.!?\n，。；！？]|\band\s+(?={english_head}))", text)
    previous_object = None
    chinese_actions = r"翻译|总结|整理|分析|归纳|归类|审查|提取|检查|润色|改写|处理|预订|购买|查询"
    chinese_prefix = r"\s*(?:(?:请|先|再|然后|首先|接着|帮我)\s*)*"
    for index in range(0, len(parts), 2):
        clause = parts[index]
        if not clause.strip():
            continue
        operation = re.match(rf"\s*{english_head}(?P<object>.+)", clause)
        if operation is None:
            operation = re.match(chinese_prefix + rf"(?:把|将)\s*(?P<object>.+?)\s*(?:{chinese_actions})(?=成|为|到|一下|\s|$)", clause)
        if operation is None:
            operation = re.match(chinese_prefix + rf"(?:{chinese_actions})\s*(?P<object>.+)", clause)
        if operation is None:
            previous_object = None
            continue
        obj = operation.group('object')
        if previous_object is not None:
            obj = re.sub(r"^(?:its|their)\s+", lambda _: previous_object + ' ', obj, count=1)
            obj = re.sub(r"^(?:it|them)\b", lambda _: previous_object, obj, count=1)
            obj = re.sub(r"^(?:其中|它们|其(?!他|它|余|实)|它)(?:的)?", lambda _: previous_object + ' ', obj, count=1)
            parts[index] = clause[:operation.start('object')] + obj + clause[operation.end('object'):]
        obj = re.split(r"\b(?:into|to|as)\b", obj, maxsplit=1)[0].strip()
        obj = re.split(r"(?:成|为|到)(?:英文|英语|中文|汉语|法语|日语|德语|西班牙语|pdf|csv|json|表格|列表|摘要)", obj, maxsplit=1)[0].strip()
        obj = re.sub(r"^(?:a|an|the)\s+", '', obj)
        ambiguous = re.search(r"\b(?:and|or)\b|^(?:it|its|them|their)\b|^(?:其中|其|它|他们|这些|上述)", obj)
        previous_object = obj if obj and not ambiguous else None
    return ''.join(parts)


def _normalize_task_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).lower()
    actions = (r"analy[sz]\w*|synthesi[sz]\w*|categori[sz]\w*|summari[sz]\w*|prioriti[sz]\w*|"
               r"group\w*|cluster\w*|translat\w*|handle|manage|book|buy|reserve|refactor|debug|review|rewrite|send")
    # shortcut: English operation negation keeps quantity/permission conditions; extend with explicit scope cases.
    normalized = re.sub(rf"\b(?:do not|don't|never)\s+(?P<action>{actions})\b"
                        r"(?:(?!\b(?:but|however|instead|(?:and\s+)?then|and\s+(?:please|be\s+sure\s+to))\b)[^,;.!?\n])*",
                        lambda match: match.group(0) if match.group('action') in {"handle", "manage", "book", "buy", "reserve"} and re.search(
                            r"\b(?:(?:more|less|fewer)\s+than|without|unless|until|before)\b",
                            re.split(rf"\b(?:and|or)\s+(?:{actions})\b", match.group(0), maxsplit=1)[0]
                        ) else "", normalized)
    return _resolve_task_references(_strip_task_recipients(normalized, actions))


def _task_parts(text: str) -> tuple[str, ...]:
    normalized = _normalize_task_text(text)
    # shortcut: explicit operation heads, extend with independent scope regressions.
    parts = re.split(
        r"[。！？;；]\s*(?=(?:请)?(?:用|使用|调用))|"
        r"[,;.!?\n。！？；，]\s*(?=(?:再|然后|顺便|另外|同时)请?帮我)|"
        r"[,;.!?\n。！？；，]\s*(?=(?:然后|请?再|另请|同时)(?:请|帮我)?(?:用|使用|调用|整理|总结|润色|改写|翻译|分析|给|把|将))|"
        r"[,;.!?\n。！？；，]?\s*(?=(?:另外|顺便)(?:请|帮我|再)*"
        r"(?:用|使用|调用|把|将|查|看|发|做|整理|梳理|总结|润色|改写|翻译|给[^,。]{1,16}(?:发|写|回)))|"
        r"[,;。]\s*(?=分析(?:用户|客户))|"
        r"(?:\band\s+|[,;.!?\n]\s*)(?=(?:(?:please|just|then)\s+|be\s+sure\s+to\s+)*"
        r"(?:create|make|generate|prepare|build|write|handle|manage|book|buy|reserve|translate|review|check|analy[sz]e)\b)",
        normalized,
    )
    operations = []
    for part in parts:
        part = part.strip()
        if not part:
            continue
        # A style change after a preservation clause can still refer to the same draft.
        if (operations and _PROTECTED_EDIT.search(operations[-1]) and _PROSE_INPUT.search(operations[-1])
                and _PROSE_ACTION.search(part) and not _PROSE_INPUT.search(part)
                and not _supplied_text_purpose(operations[-1])):
            operations[-1] += " " + part
            continue
        # Keep shared negation and single-object edits intact. A bare conjunction
        # only separates two independently recognizable requests.
        pair = re.split(r"(?<!合)并且?(?=整理|润色)", part, maxsplit=1)
        if (len(pair) == 2 and not _NEGATED_TEXT_CLAUSE.search(part)
                and all(_supplied_text_purpose(clause) for clause in pair)):
            operations.extend(pair)
        else:
            operations.append(part)
    return tuple(operations)


def _task_tokens(text: str) -> set[str]:
    """Add narrow cross-language equivalents for common task phrasing."""

    normalized = _normalize_task_text(text)
    tokens = _tokenize(lexical_text(normalized))
    generic_action_heads = re.finditer(
        r"(?:^|[,;.!?\n]|\b(?:and|then|but)\s+)\s*(?:(?:please|just)\s+|help\s+me\s+)*"
        r"(?P<verb>create|make|generate|prepare|build)\s+(?=\w)", normalized
    )
    tokens.difference_update(match.group('verb') for match in generic_action_heads)
    for phrase, equivalent in _TASK_PHRASE_ALIASES:
        if phrase in normalized:
            tokens.update(_tokenize(equivalent))
    return tokens


def _evaluation_sort_key(item: _Evaluation) -> tuple[int, int, str]:
    return (-item.score, _TYPE_ORDER.get(item.capability.type, 99), item.capability.id)


def _rejected_sort_key(item: RejectedCandidate) -> tuple[int, str, str]:
    return (_TYPE_ORDER.get(item.type, 99), item.id, item.reason)
