from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .registry.indexer import index_repository
from .resolver import resolve_task


FIXTURE_TASK_TEXT = "根据产品简介生成中文单文件 HTML 介绍页"
FIXTURE_PRODUCT_NAME = "Agent Capability Hub"
FIXTURE_PRIMARY_CTA = "开始检索能力"
FIXTURE_OUTPUT = Path(".scratch/verification/landing-page/index.html")
EXPECTED_FIXTURE_CAPABILITIES = ["frontend", "landing-page-generator"]

_EXTERNAL_RESOURCE_PATTERNS = (
    ("external_url", re.compile(r"https?://|(?<![A-Za-z])//(?:cdn|fonts)\.", re.IGNORECASE)),
    ("external_script", re.compile(r"<script\b[^>]+\bsrc\s*=", re.IGNORECASE)),
    (
        "external_stylesheet",
        re.compile(
            r"<link\b"
            r"(?=[^>]*\brel\s*=\s*['\"][^'\"]*\bstylesheet\b[^'\"]*['\"]\s*)"
            r"(?=[^>]*\bhref\s*=)[^>]*>",
            re.IGNORECASE,
        ),
    ),
    ("css_import", re.compile(r"@import\b", re.IGNORECASE)),
    ("css_remote_url", re.compile(r"url\(\s*['\"]?(?:https?:|//)", re.IGNORECASE)),
)
_JSON_LD_SCHEMA_CONTEXT = re.compile(
    r'(["\']@context["\']\s*:\s*["\'])https://schema\.org(["\'])',
    re.IGNORECASE,
)


class FixtureVerificationError(ValueError):
    """Raised when the resolver plan or generated fixture fails acceptance."""


class _FixtureHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: set[str] = set()
        self.ids: set[str] = set()
        self.text_parts: list[str] = []
        self.has_doctype = False

    def handle_decl(self, declaration: str) -> None:
        if declaration.strip().lower() == "doctype html":
            self.has_doctype = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.add(tag.lower())
        for name, value in attrs:
            if name.lower() == "id" and value:
                self.ids.add(value)

    def handle_data(self, data: str) -> None:
        self.text_parts.append(data)

    @property
    def text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self.text_parts)).strip()


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise FixtureVerificationError(message)


def _offline_resource_check(source: str) -> None:
    # JSON-LD uses schema.org as a vocabulary identifier; it is not a resource
    # fetched by the page and therefore does not violate the offline contract.
    scanned_source = _JSON_LD_SCHEMA_CONTEXT.sub(
        lambda match: f"{match.group(1)}{' ' * len('https://schema.org')}{match.group(2)}",
        source,
    )
    for label, pattern in _EXTERNAL_RESOURCE_PATTERNS:
        match = pattern.search(scanned_source)
        if match:
            raise FixtureVerificationError(
                f"fixture contains external resource reference ({label}) at offset {match.start()}"
            )


def validate_fixture_html(output_path: Path) -> dict[str, Any]:
    """Validate the fixed HTML acceptance artifact without executing it."""
    _require(output_path.is_file(), f"fixture output is missing: {output_path}")
    source = output_path.read_text(encoding="utf-8")
    _require(source.strip(), "fixture output is empty")

    parser = _FixtureHTMLParser()
    try:
        parser.feed(source)
        parser.close()
    except Exception as exc:  # pragma: no cover - HTMLParser errors vary by Python version.
        raise FixtureVerificationError(f"fixture is not parseable HTML: {exc}") from exc

    text = parser.text
    for tag in ("html", "head", "body", "title", "style", "main", "section"):
        _require(tag in parser.tags, f"fixture is missing <{tag}>")
    _require(parser.has_doctype, "fixture is missing <!doctype html>")
    _require(FIXTURE_PRODUCT_NAME in text, "fixture is missing the product name")
    _require("本地能力中枢" in text, "fixture is missing the Chinese product description")
    _require("Codex" in text and "Hermes" in text, "fixture is missing the target audience")
    _require(FIXTURE_PRIMARY_CTA in text, "fixture is missing the primary CTA")
    _require("workflow" in parser.ids, "fixture is missing the workflow section")
    _offline_resource_check(source)

    return {
        "path": str(output_path),
        "bytes": len(source.encode("utf-8")),
        "tags": sorted(parser.tags),
        "sections": sorted(parser.ids),
        "checks": {
            "doctype": True,
            "product_name": True,
            "description": True,
            "audience": True,
            "primary_cta": True,
            "workflow_section": True,
            "offline_resources": True,
        },
    }


def verify_fixture(
    root: Path,
    output_path: Path | None = None,
    *,
    agent: str = "codex",
) -> dict[str, Any]:
    """Verify the resolver contract and the caller-produced HTML fixture."""
    root = root.resolve()
    output = (root / (output_path or FIXTURE_OUTPUT)).resolve()
    plan = resolve_task(FIXTURE_TASK_TEXT, index_repository(root), agent=agent)
    selected = [item.id for item in plan.selected]
    _require(
        selected == EXPECTED_FIXTURE_CAPABILITIES,
        f"unexpected fixture plan: expected {EXPECTED_FIXTURE_CAPABILITIES}, got {selected}",
    )

    html_report = validate_fixture_html(output)
    return {
        "task_text": FIXTURE_TASK_TEXT,
        "agent": plan.agent,
        "selected": selected,
        "html": html_report,
    }
