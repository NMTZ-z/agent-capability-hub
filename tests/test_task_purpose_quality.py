"""Purpose matching from narrow source metadata; all package text is synthetic."""
from pathlib import Path
import copy
import os
import subprocess
import sys
import tempfile
import unittest

from ach.maintainer_library import HostDecision
from ach.maintainer_results import digest
from ach.importer.workbuddy import package_metadata
from ach.planning import resolve_task_response
from ach.review_catalog import build_review_release
from ach.review_choice_library import ReviewChoiceLibrary
from tests.test_maintainer_library import commit, git
from tests.test_planning import write_formal_skill
from tests.test_review_catalog import minimal_catalog


class TaskPurposeQualityTests(unittest.TestCase):
    def test_lint_suggests_only_labeled_terms_without_promoting_them(self):
        from dataclasses import replace
        from ach.purpose_catalog import lint_review_choice_catalog
        cap = next(c for c in self.library.capabilities() if c.id == "humanizer")
        descriptions = ["改写提纲。触发词：「青芷」「改写」「青芷」。", "触发词：整理提纲、材料归纳.",
                        "请勿使用触发词：错误名称。", "This sentence is not a trigger."]
        cap = replace(cap, description=" ".join(descriptions),
                      source_metadata={**cap.source_metadata, "purpose_descriptions": descriptions})
        item, = lint_review_choice_catalog([cap], items=True)["items"]
        self.assertEqual(item["description_trigger_hints"], ["青芷", "改写", "整理提纲", "材料归纳"])
        self.assertEqual(item["trigger_source"], "description_only")
        self.assertEqual(item["triggers_status"], "unknown")
        self.assertIn("triggers", item["missing"])
        self.assertFalse(cap.tags)

    def test_catalog_lint_distinguishes_missing_fields_from_chinese_text(self):
        import io
        import json
        from contextlib import redirect_stdout
        from ach.cli import main

        def run(*options):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(["--root", str(self.root), "catalog-lint", *options]), 0)
            return json.loads(out.getvalue())

        overview = run()
        self.assertNotIn("items", overview)
        report = run("--items")
        self.assertEqual(len(report["items"]), overview["checked"])
        self.assertEqual(report["missing_counts"], overview["missing_counts"])
        cards = {i["id"]: i["missing"] for i in report["items"]}
        self.assertNotIn("description_zh", cards["humanizer"])
        self.assertIn("triggers", cards["humanizer"])
        self.assertIn("description_zh", cards["panshi-customer-visit-agent"])
        self.assertNotIn("chinese_description", cards["panshi-customer-visit-agent"])
        self.assertIn("display_name", cards["ai-meeting-notes"])
        self.assertEqual(report["status_counts"], overview["status_counts"])
        for field, status in (("readiness", "unknown"), ("dependency_readiness", "unverified"),
                              ("triggers_status", "unknown")):
            self.assertGreater(overview["status_counts"][field][status], 0)
            self.assertEqual(sum(overview["status_counts"][field].values()), overview["checked"])
        row = next(i for i in report["items"] if i["id"] == "humanizer")
        self.assertEqual(row["dependency_readiness"], "unverified")
        self.assertEqual(row["readiness"], "unknown")
        self.assertIn("usable_display_name", row["missing"])

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ach-task-purpose-", dir="/private/tmp")
        self.addCleanup(self.temporary.cleanup)
        base = Path(self.temporary.name)
        self.repo = base / "source"
        self.repo.mkdir()
        git(self.repo, "init", "--template=")
        self.asset_ids = [
            "skills/humanizer",
            "experts/ai-meeting-notes",
            "experts/panshi-customer-visit-agent",
            "skills/neutral-reference",
            "skills/pdf-document-maker",
            "experts/talent-recruitment",
            "skills/promotion-planner",
            "skills/novel-writing",
            "skills/khazix-writer",
        ]
        content = {
            "skills/humanizer": '''---
name: humanizer
description: "Remove signs of AI-generated writing from text and make prose more natural."
description_zh: "去除文本中的 AI 写作痕迹"
description_en: "Remove AI writing patterns from text"
version: 2.1.1
---
# Synthetic humanizer body
Avoid filler and preserve the author's meaning.
''',
            "experts/ai-meeting-notes": '''---
name: ai-meeting-notes
description: "Extract decisions and action items from meeting notes."
profession:
  en: "Meeting Notes & Action Items Extraction Expert"
  zh: "会议纪要提取专家"
---
# Synthetic meeting notes body
Record decisions, owners, and deadlines.
''',
            "experts/panshi-customer-visit-agent": '''---
name: panshi-customer-visit-agent
description: "磐石 CRM 跟进拜访助手：管理客户跟进记录与拜访打卡，支持将客户沟通资料、结构化纪要和行动项搬运录入 CRM；客户使用介绍中包含文字、数字、产品项目说明和操作边界。"
profession:
  en: "CRM Follow-up & Visit Assistant"
  zh: "跟进拜访助手"
---
# Synthetic CRM body with deliberate keyword contamination
润色首次使用介绍 去AI腔 polish first-run introduction AI writing patterns
真实开发进展整理会议纪要决定行动项 turn the real project update into meeting notes decisions action items
''',
            "skills/neutral-reference": '''---
name: neutral-reference
description: "Keep short reference notes organized."
---
# Synthetic neutral reference
''',
            "skills/pdf-document-maker": '''---
name: pdf-document-maker
description: "Generate high-quality designed PDF documents."
description_zh: "生成高质量、版式精美的 PDF 文档"
description_en: "Generate high-quality designed PDF documents"
profession:
  en: "Designer"
  zh: "设计师"
---
# Synthetic PDF body
Turn supplied material into a polished PDF document.
''',
            "experts/talent-recruitment": '''---
name: talent-recruitment
description: "招聘筛选与面试评估，整理候选人资料和中文介绍，说明招聘流程与项目目标；保留数字、文字与当前使用边界。"
profession:
  en: "Talent Recruitment & Candidate Screening Specialist"
  zh: "招聘筛选与面试评估专员"
---
# Synthetic recruitment body with deliberate keyword contamination
PDF 项目说明 两页中文 PDF 首次使用流程 产品目标 generate designed PDF documents
''',
            "skills/promotion-planner": '''---
name: promotion-planner
description: "Plan promotional campaigns for products and projects. Draft Chinese product introductions, explain current use flows, targets and results, and prepare clear user-facing descriptions."
description_zh: "规划产品与项目推广，撰写中文产品介绍，说明当前使用流程、目标和结果，并准备清晰的用户说明。"
---
# Synthetic promotion body
Create promotional campaign plans.
''',
            "skills/novel-writing": '''---
name: novel-writing
description: "Creative writing for fictional novels, scenes, characters, narrative arcs, and long-form story development."
---
# Synthetic novel body
Develop fictional scenes and story outlines.
''',
            "skills/khazix-writer": '''---
name: khazix-writer
description: "Write clear Chinese text and product introductions. Preserve numbers, explain current usage, and describe project goals and user flows."
---
# Synthetic copywriter body
Write explanatory product copy.
''',
        }
        incidental = {
            "general-translator": "翻译多种语言的文本。",
            "charity-tools": "公益机构数字化工具助手，帮助社会组织选择产品并提示机构合规边界。使用说明要求保留数字和文字。",
            "translation-polisher": "学术论文中英互译与润色工具。使用时保留数字和原文结构。",
            "compressed-messages": "超压缩沟通模式：去除废话并保留技术精度。使用时减少文字。",
            "campus-recruiting": "当用户询问校园招聘时使用，包括投递流程与面试指导。通过官方接口获取实时岗位数据。",
            "shopping-summary": "购物消费助手，支持商品总结、对比与推荐。按流程展示结果。",
            "cloud-docs": "在线云文档平台。支持使用 PDF、整理项目说明并获取结果。",
        }
        for skill_id, description in incidental.items():
            asset_id = "skills/" + skill_id
            self.asset_ids.append(asset_id)
            content[asset_id] = f"---\nname: {skill_id}\ndescription: {description}\n---\nSynthetic guidance.\n"
        for asset_id, text in content.items():
            package = self.repo / asset_id
            package.mkdir(parents=True, exist_ok=True)
            if asset_id.startswith("skills/"):
                path = package / "SKILL.md"
            else:
                agents = package / "agents"
                agents.mkdir()
                path = agents / f"{asset_id.split('/', 1)[1]}.md"
            path.write_text(text, encoding="utf-8")

        catalog = minimal_catalog()
        for item, asset_id in zip(catalog["items"], self.asset_ids[:4]):
            item["asset_id"] = asset_id
        for asset_id in self.asset_ids[4:]:
            item = copy.deepcopy(catalog["items"][0])
            item["asset_id"] = asset_id
            catalog["items"].append(item)
            catalog["primary_counts"][item["primary_conclusion"]] += 1
            catalog["overlapping_tag_counts"]["normal_use_note"] += 1
        catalog["total_assets"] = len(self.asset_ids)
        catalog["review_recorded_count"] = len(self.asset_ids)
        catalog["first_setup_groups"]["no_explicit_issue_including_use_notes"] += len(self.asset_ids[4:])
        self.commit = commit(self.repo)
        catalog["source"] = {"repository": self.repo.as_uri(), "commit": self.commit}
        for item in catalog["items"]:
            item["review_version"] = self.commit
        manifest = build_review_release(
            catalog, release_id="purpose-quality-v1", publisher="Synthetic fixture",
            statement="Original local metadata only; no execution authority.",
        )
        self.root = base / "data"
        self.library = ReviewChoiceLibrary(
            self.root, consent_handler=lambda _: HostDecision(True, "synthetic-purpose-fixture"),
        )
        job_id = self.library.choose(
            manifest, expected_digest=digest(manifest), selected_ids=self.asset_ids,
        )["job_id"]
        self.library.resume(job_id, local_repository=self.repo)

    def selected_ids(self, task):
        response = resolve_task_response(self.root, task)
        return {item["id"] for item in response["selected"]}, response

    def add_formal_skill(self, skill_id, description, tags=None):
        write_formal_skill(self.root, skill_id)
        manifest = self.root / "library" / "skills" / skill_id / "manifest.toml"
        text = manifest.read_text(encoding="utf-8")
        text = text.replace('description = "Generate HTML landing pages."',
                            f'description = "{description}"')
        if tags is not None:
            text = text.replace('tags = ["html", "landing-page", "介绍页"]',
                                "tags = [" + ", ".join(f'"{tag}"' for tag in tags) + "]")
        manifest.write_text(text, encoding="utf-8")

    def test_mcp_summary_omits_unknowns_and_the_card_preserves_evidence(self):
        from unittest.mock import patch
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        modules = dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), fake_mcp_modules()))
        with patch.dict(sys.modules, modules):
            tools = create_server(self.root).tools
        results = tools["search_capabilities"]("humanizer")
        summary = next(i for i in results["items"] if i["id"] == "humanizer")
        self.assertNotIn("readiness", summary)
        self.assertNotIn("source_metadata", summary)
        self.assertNotIn("catalog_source_metadata", summary)
        self.assertFalse(results["execution_authorized"])
        self.assertIn("AI 写作痕迹", summary["description"])
        step = summary["next_call"]
        import json
        card = tools[step["tool"]](**step["arguments"])
        self.assertLess(len(json.dumps(card, ensure_ascii=False)), 1000)
        self.assertNotIn("body", card)
        self.assertFalse(card["execution_authorized"])
        self.assertEqual(card["review_status"], summary["review_status"])
        for key in ("tags", "domains", "functions", "triggers", "source_metadata", "catalog_source_metadata"):
            self.assertNotIn(key, card)
        read = card["next_call"]
        self.assertEqual(read["tool"], "read_capability_resource")
        page = tools[read["tool"]](**read["arguments"])
        self.assertEqual(page["id"], card["id"])
        self.assertFalse(page["execution_authorized"])
        self.assertIn("Synthetic humanizer", page["body"])
        full = tools[step["tool"]](**step["arguments"], detail="full")
        self.assertEqual(full["readiness"], "unknown")
        self.assertEqual(full["review"]["primary_conclusion"], summary["review_status"])
        self.assertEqual(len(full["source_metadata"]["purpose_evidence"]["source_blob_oid"]), 40)
        self.assertEqual(read["arguments"]["read_binding"]["manifest_digest"], full["manifest_digest"])
        audited = tools["search_capabilities"]("humanizer", detail="full")
        self.assertEqual(next(i for i in audited["items"] if i["id"] == "humanizer"), full)
        self.assertNotIn("body", full)
        self.assertNotIn("catalog_source_metadata", full)
        for key in ("review", "manifest_digest", "result_digest", "purpose_descriptions", "scope_note"):
            self.assertNotIn(key, full["source_metadata"])
        for key in ("tags", "domains", "functions", "triggers"):
            self.assertNotIn(key, full)
        original = self.library.card("humanizer", "skill")
        self.assertIn("review", original["source_metadata"])
        self.assertIn("catalog_source_metadata", original)
        self.assertEqual(original["review"], full["review"])
        typed = tools["inspect_skill"]("humanizer")
        self.assertNotIn("catalog_source_metadata", typed)
        self.assertEqual(typed["source_metadata"]["purpose_evidence"], full["source_metadata"]["purpose_evidence"])
        self.assertEqual(typed["body"], self.library.read("humanizer", "skill")["body"])
        self.assertEqual(typed["usage_feedback"]["report_arguments"]["read_binding"], read["arguments"]["read_binding"])

    def test_search_and_resolution_share_the_prose_purpose(self):
        for query in ("润色", "去除 AI 味", "稿子去掉机器味"):
            with self.subTest(query=query):
                ids = [item["id"] for item in self.library.search(query)]
                self.assertIn("humanizer", ids)
                self.assertNotIn("panshi-customer-visit-agent", ids)

    def test_bilingual_natural_tasks_select_declared_purpose_not_crm_body(self):
        for task in (
            "润色首次使用介绍，去除 AI 腔",
            "请润色这段 ACH 首次使用介绍，去掉 AI 腔，保留数字和使用边界，让文字自然清楚。",
            "Polish the first-run introduction to remove AI writing patterns",
        ):
            with self.subTest(task=task):
                selected, _ = self.selected_ids(task)
                self.assertIn("humanizer", selected)
                self.assertNotIn("panshi-customer-visit-agent", selected)
                self.assertNotIn("khazix-writer", selected)
                self.assertNotIn("novel-writing", selected)
                self.assertNotIn("promotion-planner", selected)

        for task in (
            "把真实开发进展整理成会议纪要、决定和行动项",
            "请把 ACH 项目的进展记录整理成会议纪要，提取决定、行动项、负责人和待确认问题。",
            "Turn the real project update into meeting notes with decisions and action items",
        ):
            with self.subTest(task=task):
                selected, _ = self.selected_ids(task)
                self.assertIn("ai-meeting-notes", selected)
                self.assertNotIn("panshi-customer-visit-agent", selected)

    def test_role_order_cannot_make_a_generic_action_a_leading_purpose(self):
        program = """
from ach.registry.models import Capability
from ach.resolver import resolve_task
capability = Capability(
    id="meeting-extractor", type="expert", name="Meeting extractor",
    description="Extract decisions from meeting notes.",
    asset_path="library/experts/meeting-extractor", trust_level="reviewed",
    source_metadata={"admission_kind": "review_choice_v1",
                     "purpose_descriptions": ["Extract decisions from meeting notes."],
                     "purpose_role_context": ["会议纪要提取专家"]},
)
assert not resolve_task("请提取内容", [capability]).selected
"""
        for seed in range(20):
            with self.subTest(seed=seed):
                env = {key: value for key, value in os.environ.items()
                       if key not in {"PYTHONHOME", "PYTHONPATH"}}
                env["PYTHONHASHSEED"] = str(seed)
                result = subprocess.run([sys.executable, "-c", program], env=env,
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_leading_two_character_purpose_still_matches(self):
        selected, _ = self.selected_ids("请把下面这段话翻译成法语")
        self.assertIn("general-translator", selected)

    def test_primary_purpose_rejects_incidental_conditions_and_cjk_fragments(self):
        unrelated = {
            "charity-tools", "translation-polisher", "compressed-messages",
            "campus-recruiting", "shopping-summary", "cloud-docs",
        }
        for task, wanted in (
            ("请润色这段 ACH 首次使用介绍，去掉 AI 腔，保留数字和使用边界，让文字自然清楚。", "humanizer"),
            ("请把 ACH 的产品总纲整理为两页中文 PDF 项目说明，列明产品目标、首次使用流程和当前获取实测结果。", "pdf-document-maker"),
        ):
            with self.subTest(task=task):
                selected, _ = self.selected_ids(task)
                self.assertIn(wanted, selected)
                self.assertFalse(selected & unrelated, selected & unrelated)

    def test_unrelated_task_remains_unmatched(self):
        for task in (
            "计算储气洞库的疲劳寿命",
            "Compute the orbit of Mars",
            "Estimate fatigue life for an energy storage cavern",
            "Ask a designer to plan a garden",
            "请设计师规划花园",
            "去掉图片背景",
            "Remove mold from bathroom tiles",
        ):
            with self.subTest(task=task):
                selected, response = self.selected_ids(task)
                self.assertEqual(selected, set())
                self.assertEqual(response["continuation"]["state"], "no_match")

    def test_description_evidence_stands_on_its_own_for_domain_tasks(self):
        crm, _ = self.selected_ids("整理客户沟通资料并录入系统")
        self.assertIn("panshi-customer-visit-agent", crm)

        meeting, _ = self.selected_ids("Extract decisions from the transcript")
        self.assertIn("ai-meeting-notes", meeting)

    def test_compact_explicit_writing_purpose_matches_both_library_sources(self):
        self.add_formal_skill("clear-product-descriptions", "Write clear product descriptions.")

        review_choice, _ = self.selected_ids("Write a product introduction in Chinese")
        self.assertIn("khazix-writer", review_choice)

        ordinary, _ = self.selected_ids("Write a product description")
        self.assertIn("clear-product-descriptions", ordinary)

    def test_compact_purpose_still_obeys_explicit_context_tag(self):
        self.add_formal_skill(
            "medical-description-writer", "Write clear product descriptions.", tags=["context:medical"]
        )
        selected, response = self.selected_ids("Write a product description")
        self.assertNotIn("medical-description-writer", selected)
        self.assertEqual(response["continuation"]["state"], "no_match")

    def test_cjk_single_word_does_not_count_as_three_overlap_tokens(self):
        for skill_id, description in (
            ("language-repeat-spaced", "中文 中文 中文"),
            ("language-repeat-concatenated", "中文中文中文"),
        ):
            with self.subTest(description=description):
                self.add_formal_skill(skill_id, description, tags=["中文"])
                selected, response = self.selected_ids("中文")
                self.assertEqual(selected, set())
                self.assertEqual(response["continuation"]["state"], "no_match")

    def test_pdf_document_task_ignores_recruitment_and_crm_body_terms(self):
        for task in (
            "请把 ACH 的产品总纲整理为两页中文 PDF 项目说明，列明产品目标、首次使用流程和当前获取实测结果。",
            "请把项目总纲整理成两页中文 PDF 项目说明，列出产品目标、首次使用流程和当前获取实测结果",
        ):
            with self.subTest(task=task):
                selected, _ = self.selected_ids(task)
                self.assertIn("pdf-document-maker", selected)
                self.assertNotIn("talent-recruitment", selected)
                self.assertNotIn("panshi-customer-visit-agent", selected)
                self.assertNotIn("promotion-planner", selected)
                self.assertNotIn("khazix-writer", selected)
                self.assertNotIn("novel-writing", selected)

    def test_library_exposes_only_bounded_bilingual_metadata_with_git_evidence(self):
        cards = self.library.capabilities()
        humanizer = next(item for item in cards if item.id == "humanizer")
        meeting = next(item for item in cards if item.id == "ai-meeting-notes")
        crm = next(item for item in cards if item.id == "panshi-customer-visit-agent")

        self.assertIn("去除文本中的 AI 写作痕迹", humanizer.description)
        self.assertIn("Remove AI writing patterns from text", humanizer.description)
        self.assertEqual(meeting.name, "会议纪要提取专家")
        self.assertNotIn("Meeting Notes & Action Items Extraction Expert", meeting.tags)
        self.assertEqual(meeting.source_metadata["purpose_role_context"], [
            "Meeting Notes & Action Items Extraction Expert", "会议纪要提取专家",
        ])
        evidence = meeting.source_metadata["purpose_evidence"]
        self.assertEqual(evidence["source_path"], "agents/ai-meeting-notes.md")
        self.assertEqual(len(evidence["source_blob_oid"]), 40)
        self.assertIn("profession.en", evidence["fields"])
        self.assertIn("profession.zh", evidence["fields"])
        self.assertIn("结构化纪要", crm.description)
        self.assertNotIn("body", humanizer.to_catalog_dict())
        self.assertNotIn("body", meeting.to_catalog_dict())

    def test_frontmatter_whitelist_parses_bounded_bilingual_fields_and_rejects_complex_values(self):
        valid = package_metadata('''---
description_zh: "去除文本中的 AI 写作痕迹"
description_en: "Remove AI writing patterns from text"
profession:
  en: "Meeting: Notes & Action Items Expert"
  zh: "会议纪要提取专家"
---
Synthetic body is ignored.
''')
        self.assertEqual(valid["description_zh"], "去除文本中的 AI 写作痕迹")
        self.assertEqual(valid["description_en"], "Remove AI writing patterns from text")
        self.assertEqual(valid["profession"], {
            "en": "Meeting: Notes & Action Items Expert", "zh": "会议纪要提取专家",
        })

        invalid_values = (
            "profession:\n  en:\n    title: nested mapping\n  zh: 会议纪要提取专家",
            "profession:\n  en: First value\n  en: Duplicate value",
            "profession: null",
            "profession:\n  en: ~\n  zh: 会议纪要提取专家",
            "profession:\n  en: " + '"Valid title"\n\tzh: "Malformed tab indentation"',
        )
        for invalid in invalid_values:
            with self.subTest(frontmatter=invalid):
                parsed = package_metadata(f"---\n{invalid}\n---\nIgnored body.\n")
                self.assertNotIn("profession", parsed)

        null_descriptions = package_metadata(
            "---\ndescription_zh: null\ndescription_en: ~\n---\nIgnored body.\n")
        self.assertNotIn("description_zh", null_descriptions)
        self.assertNotIn("description_en", null_descriptions)


if __name__ == "__main__":
    unittest.main()
