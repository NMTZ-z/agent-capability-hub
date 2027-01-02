"""Extract a small, bounded set of title and purpose phrases from Markdown."""

from __future__ import annotations

import re


_MAX_CHARS = 65_536
_MAX_LINES = 512
_MAX_TERMS = 8
_MAX_TERM_CHARS = 180
_HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})")
_URL = re.compile(r"(?i)(?:https?://|www\.)\S+")
_INLINE = re.compile(r"\x60[^\x60]*\x60")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_PURPOSE = re.compile(
    r"(?i)^(?:purpose|description|overview|about|what (?:it|this) (?:does|is)|"
    r"core (?:purpose|capabilities?)|capabilities|功能|用途|概述|简介|核心职责|任务)$"
)
_SKIP = re.compile(
    r"(?i)(?:^|\b)(?:examples?|usage|install(?:ation)?|setup|requirements?|steps?|"
    r"commands?|configuration|troubleshooting|reference|faq|outputs?|samples?|"
    r"quick[ -]?start|tutorial|dependencies|inputs?|authorization|permissions?)"
    r"(?:\b|$)|示例|用法|安装|配置|步骤|教程|故障|参考|输入|输出|授权|许可"
)
_PROCEDURE = re.compile(
    r"(?i)^(?:step\s*\d+\b|run the command\b|copy and paste\b|paste this\b|"
    r"click\b|open the\b|install the\b|go to\b|enter your\b|"
    r"for example\b|e\.g\.\b|例如\b|比如\b|示例[:：])"
)
_SENTENCE = re.compile(r"(?<=[.!?。！？;；])\s+|(?<=[。！？;；])")


def _frontmatter_end(lines: list[str]) -> int | None:
    if not lines or lines[0].strip(" \t") != "---":
        return 0
    return next((i + 1 for i, line in enumerate(lines[1:128], 1)
                 if line.strip(" \t") == "---"), None)


def _clean(value: str) -> str:
    value = _LINK.sub(r"\1", value)
    value = _INLINE.sub(" ", value)
    value = re.sub(r"<[^>]*>", " ", value)
    value = re.sub(r"[*_~]", "", value)
    return " ".join(value.split())


def entry_terms(body: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return concise headings and purpose sentences, excluding examples and instructions."""
    if not isinstance(body, str) or not body:
        return (), ()

    lines = body[:_MAX_CHARS].splitlines()[:_MAX_LINES]
    start = _frontmatter_end(lines)
    if start is None:
        return (), ()

    sections = []
    level, heading, content = 0, "", []
    fence, fence_length = "", 0
    comment = False

    def save():
        if heading or content:
            sections.append((level, heading, content.copy()))

    for raw in lines[start:]:
        marker = _FENCE.match(raw)
        if fence:
            if marker and raw.lstrip()[0] == fence and len(marker[1]) >= fence_length:
                fence, fence_length = "", 0
            continue
        if marker:
            fence, fence_length = raw.lstrip()[0], len(marker[1])
            continue
        if comment:
            if "-->" not in raw:
                continue
            raw, comment = raw.split("-->", 1)[1], False
        if "<!--" in raw:
            before, after = raw.split("<!--", 1)
            raw = before + after.split("-->", 1)[1] if "-->" in after else before
            comment = "-->" not in after
        if not raw.strip() or raw.lstrip().startswith((">", "|")):
            continue
        match = _HEADING.match(raw)
        if match:
            save()
            level, heading, content = len(match[1]), _clean(match[2]), []
            continue
        if _URL.search(raw) or raw.lstrip().startswith(("<", "\x60\x60\x60", "~~~")):
            continue
        content.append(raw.strip())

    save()

    titles = []
    for _, title, _ in sections:
        if not title or _SKIP.search(title) or _PURPOSE.fullmatch(title) or len(title) > 96:
            continue
        if title not in titles:
            titles.append(title)
        if len(titles) == _MAX_TERMS:
            break

    lead = next((row for row in sections if row[0] in {0, 1} and row[2]), None)
    purpose = [row for row in sections if _PURPOSE.fullmatch(row[1])]
    if purpose:
        chosen = ([lead] if lead else []) + purpose
    elif lead:
        chosen = [lead]
    else:
        first = next((row for row in sections
                      if row[0] in {2, 3} and row[1] and not _SKIP.search(row[1])), None)
        chosen = [first] if first else []

    phrases = []
    for section in chosen:
        if section is None:
            continue
        text = " ".join(section[2])
        if not text or _URL.search(text) or len(text) > _MAX_TERM_CHARS * 3:
            continue
        for phrase in _SENTENCE.split(_clean(text)):
            phrase = phrase.strip()
            if (not phrase or len(phrase) > _MAX_TERM_CHARS
                    or _PROCEDURE.search(phrase) or re.match(r"^\d+[.)]\s", phrase)):
                continue
            if phrase not in phrases:
                phrases.append(phrase)
            if len(phrases) == _MAX_TERMS:
                return tuple(titles), tuple(phrases)
    return tuple(titles), tuple(phrases)
