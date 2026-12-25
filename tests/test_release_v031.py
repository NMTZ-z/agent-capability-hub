"""Offline public fixtures, independent of the user's installed directory."""
from dataclasses import replace
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ach.planning import resolve_task_response
from ach.resolver import resolve_task
from tests.test_english_purpose_precision import card
from tests.test_planning import write_formal_skill
from tests import test_review_choice_query_snapshot as fixtures


class ReleaseQualityTests(unittest.TestCase):
    def test_direct_purpose_beats_a_passing_mention_in_another_type(self):
        assets = [card("river", "skill", "Remove AI writing patterns in prose."),
                  card("decks", "expert", "Create presentations and edit prose for slide titles."),
                  card("sky", "skill", "Edit PDF documents, rewrite text and change layouts."),
                  card("code-review-team", "expert", "Check submitted patches for regressions."),
                  card("artist", "skill", "Create animations, review code examples in tutorials.")]
        for task, expected in [("去机器味，帮我把文稿改顺口", "river"),
                               ("Can you help review this pull request?", "code-review-team")]:
            with self.subTest(task=task):
                self.assertEqual([r.id for r in resolve_task(task, assets).selected], [expected])

    def test_new_names_and_mixed_intents(self):
        assets = [card("video-frame-extractor", "skill", "Export stills from local clips."),
                  card("mail-digest", "skill", "Create a daily summary of email messages."),
                  replace(card("reader", "expert", "Review a book."), name="蓝鲸")]
        for task, expected in [("请从视频里截取关键帧", {"video-frame-extractor"}),
                               ("整理邮件日报，给我收件箱摘要", {"mail-digest"}),
                               ("请蓝鲸专家看一看", {"reader"}),
                               ("用 mail-digest 工具整理，然后用 video-frame-extractor 技能取图",
                                {"video-frame-extractor", "mail-digest"})]:
            with self.subTest(task=task):
                self.assertEqual({r.id for r in resolve_task(task, assets).selected}, expected)

    def test_mentions_and_soft_negation_do_not_execute(self):
        assets = [card("nuwa-skill", "skill", "女娲造人，蒸馏人物思维。"),
                  card("patch", "expert", "Review code."),
                  card("file-box", "skill", "Help with office files."),
                  card("image", "skill", "OCR scanned images.")]
        for task in ("我只想知道什么叫代码审查", "这次先别做代码审查", "聊聊《女娲造人》这个故事",
                     "Help with these files please", "我想了解 OCR 的含义"):
            with self.subTest(task=task):
                self.assertFalse(resolve_task(task, assets).selected)

    def test_specialized_incident_tool_is_not_a_general_build_diagnosis(self):
        cards = [card("crash-lab", "skill", "Debug crashes and crash dumps."),
                 card("diagnose", "skill", "Investigate the root cause of software failures.")]
        selected = resolve_task("CI 构建失败，帮我定位根本原因", cards).selected
        self.assertEqual([c.id for c in selected], ["diagnose"])
        self.assertIn("crash-lab", {c.id for c in resolve_task("分析 crash 堆栈", cards).selected})

    def test_general_news_does_not_default_to_a_narrow_sector(self):
        cards = [card("news-summary", "skill", "Summarize today's news."),
                 card("stock-monitor", "skill", "整理每日财经要闻，盯住股票价格。")]
        self.assertEqual([c.id for c in resolve_task("汇总当日要闻，做成早报", cards).selected],
                         ["news-summary"])

    def test_typed_consumer_fields_reject_false_provenance_and_new_versions(self):
        from ach.response_views import consumer_fields
        from ach.review_catalog import builtin_review_release
        source = builtin_review_release()["source"]
        meta = dict(admission_kind="review_choice_v1", source_repository=source["repository"],
                    source_commit=source["commit"], review_version=source["commit"],
                    review={"primary_conclusion": "specific_issues"})
        data = dict(id="quartz", type="skill", source_metadata=meta,
                    trust_level="reviewed", catalog_status="enabled")
        self.assertNotIn("suite", consumer_fields(data))
        fields = consumer_fields(data, managed=True)
        self.assertTrue(fields["reviewed"])
        self.assertEqual(fields["suite"], "WorkBuddy")
        self.assertEqual(fields["review_status"], "specific_issues")
        self.assertFalse(fields["execution_authorized"])
        meta["admission_kind"] = "review_choice_version_v1"
        self.assertFalse(consumer_fields(data, managed=True)["reviewed"])

    def test_consumer_identity_requires_a_real_review_and_an_enabled_skill(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_formal_skill(root, "quill")
            write_formal_skill(root, "draft", catalog_status="pilot")
            for slug, approved in [("quill", True), ("draft", False)]:
                plan = resolve_task_response(root, "@" + slug, include_pilot=True)
                row, = plan["selected"]
                self.assertIs(row["reviewed"], approved)
                self.assertEqual((row["capability_type"], row["capability_id"]), ("skill", slug))
                self.assertEqual(row["read_binding"], row["next_call"]["arguments"]["read_binding"])
                self.assertNotIn("suite", row)
                self.assertFalse(row["execution_authorized"])


class DiscoveryCacheTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.ReviewChoiceQuerySnapshotTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture

    def test_metadata_cache_does_not_survive_tamper_or_withdrawal(self):
        library = self.f.service
        library.prepare_discovery()
        with patch.object(library, "_verify_complete", wraps=library._verify_complete) as verify:
            rows = library.discovery_rows()
            self.assertFalse(verify.called)
            self.assertTrue(all(not row.capability.body and "body" not in row.card for row in rows))
            item = self.f.ids[0]
            entry = library._entry(item) / "complete/SKILL.md"
            previous = entry.stat()
            original = entry.read_bytes()
            entry.write_bytes(b"X" + original[1:])
            os.utime(entry, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            changed = library.discovery_rows()
            self.assertTrue(verify.called)
            self.assertNotIn(item.split("/")[1], [row.capability.id for row in changed])
            entry.write_bytes(original)
            self.assertEqual(len(library.discovery_rows()), len(rows))
            library.withdraw(self.f.job_id)
            self.assertEqual(library.discovery_rows(), [])

    def test_review_state_is_not_inferred_from_repository_label(self):
        plan = resolve_task_response(self.f.root, "@fixture-0")
        item, = plan["selected"]
        self.assertTrue(item["reviewed"])
        self.assertNotIn("suite", item)
        self.assertIn("manifest_digest", item["read_binding"])
