"""Observable task and discovery behavior with synthetic, offline packages."""
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from ach.importer.workbuddy import package_metadata
from ach.planning import resolve_task_response
from ach.resolver import resolve_task
from tests.test_english_purpose_precision import card


class ChineseRoutingTests(unittest.TestCase):
    def test_minutes_from_recordings_preserve_the_transcript_prerequisite(self):
        cards = [card("editor", "skill", "去除文稿中的 AI 写作痕迹"),
                 card("minutes", "expert", "Summarize a meeting and extract action items."),
                 card("pages", "skill", "会议纪要和周报在线生成网页。")]
        plan = resolve_task("先把这场会议的录音整理成纪要，再润色这份公告。", cards)
        self.assertEqual([v.id for v in plan.selected], ["minutes", "editor"])
        self.assertIn("转写", str(plan.missing))
        self.assertTrue(plan.needs_clarification)
        for request in ("整理会议录音的转写稿，列出决定。", "根据会议录音的文字版整理纪要。"):
            with self.subTest(task=request):
                plan = resolve_task(request, cards)
                self.assertEqual([v.id for v in plan.selected], ["minutes"])
                self.assertFalse(plan.missing)
        for task in ("只下载会议录音", "不要整理会议录音，帮我润色这份公告。"):
            with self.subTest(task=task):
                plan = resolve_task(task, cards)
                self.assertNotIn("转写", str(plan.missing))
                self.assertNotIn("minutes", [v.id for v in plan.selected])

    def test_polishing_documents_uses_the_content_not_the_delivery_channel(self):
        cards = [card("editor", "skill", "去除文稿中的 AI 写作痕迹"),
                 card("inbox", "skill", "发送邮件和查询邮件收件箱。"),
                 card("builder", "skill", "创建与发布报告、公告和通知。"),
                 card("minutes", "expert", "Summarize a meeting and extract action items.")]
        for task in ("帮我润色这封邮件", "润色一下这份报告", "帮我润色这个通知",
                     "润色这份公告。", "把这段发言稿润色一下", "帮我润色一下这份新闻稿",
                     "只润色已有会议纪要，不要重新整理。", "润色通知"):
            with self.subTest(task=task):
                self.assertEqual([v.id for v in resolve_task(task, cards).selected], ["editor"])
        for task in ("不要润色报告", "帮我发送这封邮件", "把这份公告翻译成英语",
                     "解释一下润色邮件的原理", "只检查这份报告，不要润色。", "请润色学术报告"):
            with self.subTest(task=task):
                self.assertNotIn("editor", [v.id for v in resolve_task(task, cards).selected])

    def test_editor_alternative_does_not_consume_the_expert_slot_for_a_different_task(self):
        cards = [card("a-editor", "expert", "润色文字使其自然"),
                 card("z-notes", "expert", "Summarize a meeting and extract action items."),
                 card("polish", "skill", "去除文章中 AI 写作痕迹")]
        for task, expected in (
            ("整理会议记录，顺便润色这段通知。", ["z-notes", "polish"]),
            ("润色这段通知，顺便整理会议记录。", ["z-notes", "polish"]),
            ("整理会议记录。请再帮我润色这段文稿。", ["z-notes", "polish"]),
            ("整理会议记录并润色文稿", ["z-notes", "polish"]),
            ("整理会议记录，同时给这份通知去除 AI 味。", ["z-notes", "polish"]),
            ("不要整理会议记录并润色文稿", []),
            ("整理会议记录，别润色这段通知。", ["z-notes"]),
            ("用 a-editor 专家润色文稿", ["a-editor"]),
            ("只润色这段文稿", ["polish"]),
        ):
            with self.subTest(task=task):
                plan = resolve_task(task, cards)
                self.assertEqual([v.id for v in plan.selected], expected)
                self.assertFalse({v.id for v in plan.rejected}.intersection(expected))
        self.assertEqual([v.id for v in resolve_task("润色这段文稿", cards[:2]).selected], ["a-editor"])

    def test_unknown_named_request_asks_for_the_name_instead_of_silent_fallback(self):
        with tempfile.TemporaryDirectory() as root:
            result = resolve_task_response(Path(root), "用青瓷鲸技能创建新的技能")
        self.assertEqual(result["missing"], ["unknown capability: 青瓷鲸"])
        self.assertIn("确认", result["continuation"]["instruction"])
        self.assertFalse(result["selected"])

    def test_short_ambiguous_keyword_explains_choices_without_authorizing_them(self):
        cards = [card("book-methods", "skill", "从原著中提取方法（拆书、技能化）"),
                 card("long-form", "skill", "长文档手稿制作，支持拆书改写"),
                 replace(card("suspended", "skill", "沉淀拆书方法"), catalog_status="suspended")]
        result = resolve_task("拆书", cards)
        self.assertFalse(result.selected)
        self.assertIn("book-methods", str(result.missing))
        self.assertIn("long-form", str(result.missing))
        self.assertNotIn("suspended", str(result.missing))

    def test_named_deployment_target_rules_out_another_platform(self):
        cards = [card("pages", "skill", "部署静态网站到 GitHub Pages"),
                 card("another", "skill", "使用其他平台部署和管理静态网站")]
        for text in ("创建并部署单页静态网站到 GitHub Pages", "帮我给静态网站部署到 GitHub Pages"):
            with self.subTest(task=text):
                self.assertEqual([c.id for c in resolve_task(text, cards).selected], ["pages"])

    def test_file_or_platform_name_alone_is_insufficient_for_an_explicit_operation(self):
        cards = [card("create", "skill", "Create beautiful PDF documents."),
                 card("join", "skill", "PDF 工具箱，支持合并、拆分以及水印。"),
                 card("video", "skill", "视频创作和运营工具"),
                 card("summary", "skill", "总结网页、音频和视频内容")]
        for task, expected in (("合并几份 PDF，加一个水印", "join"), ("总结视频里的要点", "summary")):
            with self.subTest(task=task):
                self.assertEqual([c.id for c in resolve_task(task, cards).selected], [expected])

    def test_only_typed_unique_trigger_can_fill_a_missing_name(self):
        skill = card("maker", "skill", "提取实用方法。触发词：「明镜」。")
        expert = replace(card("guide", "expert", "提取实用方法"), name="明镜")
        for task, expected in (("让明镜专家帮我提取实用方法", "guide"),
                               ("用明镜技能帮我提取实用方法", "maker"),
                               ("用明镜帮我提取实用方法", "guide")):
            with self.subTest(task=task):
                self.assertEqual([c.id for c in resolve_task(task, [skill, expert]).selected], [expected])
        plan = resolve_task("用不存在的青瓷鲸技能提取实用方法", [skill])
        self.assertEqual(plan.missing, ("unknown capability: 青瓷鲸",))
        unavailable = replace(skill, catalog_status="suspended")
        self.assertEqual(resolve_task("用明镜技能提取实用方法", [unavailable, expert]).selected, ())

    def test_name_scope_survives_fillers_exclusions_and_multiple_operations(self):
        cards = [card("ink", "skill", "去除文章中 AI 写作痕迹"),
                 card("pen", "skill", "润色文字使其自然"),
                 card("notes", "expert", "Summarize a meeting and extract action items.")]
        for task, expected in (
            ("这次不要用 pen，只检查错别字", set()),
            ("本次禁止调用 @ink，只检查错字", set()),
            ("不要用 ink 或 pen，整理会议记录", {"notes"}),
            ("请用 pen 润色，再整理会议记录", {"pen", "notes"}),
            ("请把下列句子翻译成英文：“请用 pen 润色这段文稿”", set()),
            ("请不要用 pen。另请整理会议记录", {"notes"}),
        ):
            with self.subTest(task=task):
                self.assertEqual({c.id for c in resolve_task(task, cards).selected}, expected)
        plan = resolve_task("用 @lost-writer 润色这段文字，顺便整理会议记录", cards)
        self.assertIn("lost-writer", str(plan.missing))
        self.assertEqual([v.id for v in plan.selected], ["notes"])

    def test_same_operation_uses_the_subject_to_disambiguate(self):
        cards = [card("biographer", "skill", "蒸馏人物思维框架，输出可复用的人物技能"),
                 card("book", "skill", "Distill a book into a set of reusable skills."),
                 card("advisor", "expert", "团队绩效审计与会议行动项提取"),
                 card("minutes", "expert", "Summarize a meeting and extract action items."),
                 card("academic", "skill", "学术论文中英互译、润色和 Chinglish 修复"),
                 card("casual", "skill", "去除稿件里的 AI 写作痕迹")]
        for text, expected in (
            ("把一位科学家的思维方式做成可复用的技能", "biographer"),
            ("蒸馏一个人的思考方式供我借鉴", "biographer"),
            ("把书里的方法变成可以调用的技能", "book"),
            ("整理开会时的笔记，列出结论", "minutes"),
            ("把我的英文论文改一改，改掉中式英语", "academic"),
        ):
            with self.subTest(task=text):
                self.assertEqual([c.id for c in resolve_task(text, cards).selected], [expected])

    def test_discussion_of_style_does_not_request_a_rewrite(self):
        editor = card("plain-language", "skill", "去除文稿中的 AI 写作痕迹")
        for text in ("AI 味太重", "为什么大家总说 AI 味太重？", "这个产品的宣传稿有 AI 味太重的问题",
                     "写一篇讨论如何去除 AI 味的文章", "请解释去 AI 味的原理", "不要用这种方式润色这段文稿"):
            with self.subTest(task=text):
                self.assertEqual(resolve_task(text, [editor]).selected, ())
        for text in ("请把原稿的机器生成痕迹清理一下", "帮我把这份稿件改自然一些",
                     "这段话改得口语一点，别一读就是 AI 写的", "这篇文章太生硬了，改得像聊天一样"):
            with self.subTest(task=text):
                self.assertEqual([v.id for v in resolve_task(text, [editor]).selected], ["plain-language"])

    def test_distill_a_book_distinguishes_skills_from_a_book_review(self):
        cards = [card("reader", "skill", "Distill a book into reusable skills."),
                 card("creator", "skill", "创建和维护自定义技能"),
                 card("publisher", "skill", "撰写长文档，支持拆书改写和公众号发布。")]
        for task in ("把这本书拆成一组可以复用的技能", "帮我拆书，把书里的方法论提取成技能",
                     "把这本书里的方法提炼成可执行的 Skills"):
            with self.subTest(task=task):
                self.assertEqual([c.id for c in resolve_task(task, cards).selected], ["reader"])
        self.assertNotIn("reader", [c.id for c in resolve_task("只给我一本书的内容摘要", cards).selected])

    def test_plain_language_requests_choose_the_method_not_a_related_article(self):
        cards = [card("edit-style", "skill", "去除文本中的 AI 写作痕迹"),
                 card("explain", "expert", "Use when asked to humanize AI-generated text, remove AI writing patterns."),
                 card("paper", "skill", "学术论文中英互译和润色"),
                 card("long-form", "skill", "撰写专题报道，附带去AI味和配图功能。")]
        for task in ("帮我润色一下文稿，去除一下 AI 味", "润色一下文稿", "去AI味", "去掉 AI 痕迹",
                     "这段稿子帮我改得像人写的，别那么像机器人", "文章读起来太像 AI 写的，帮我润色",
                     "把这篇文章改得自然些，少点套话", "把这篇稿子的机器味去掉"):
            with self.subTest(task=task):
                self.assertEqual([c.id for c in resolve_task(task, cards).selected], ["edit-style"])
        for task in ("润色学术论文的英文摘要", "只翻译“请帮我去除 AI 味”", "不要去除 AI 写作痕迹，只查错字",
                     "写一篇介绍 AI 味这个词的文章", "这个机器人能检测气味吗"):
            with self.subTest(task=task):
                self.assertNotIn("edit-style", [c.id for c in resolve_task(task, cards).selected])

    def test_creation_needs_an_object_that_the_candidate_supports(self):
        cards = [card("maker", "skill", "创建和维护自定义技能的指南"),
                 card("deploy", "skill", "创建并部署单页静态网站到 GitHub Pages")]
        for task, expected in (("创建", []), ("帮我创建一个新的技能", ["maker"]),
                               ("创建并部署静态网站到 GitHub Pages", ["deploy"])):
            with self.subTest(task=task):
                self.assertEqual([c.id for c in resolve_task(task, cards).selected], expected)

    def test_named_selection_is_typed_and_does_not_turn_into_a_topic_search(self):
        skill = card("mist-skill", "skill", "青岚造字。触发词：「青岚」「造字」。")
        expert = card("mist", "expert", "提炼人物思考框架")
        expert = replace(expert, name="思维顾问",
                         source_metadata={**expert.source_metadata, "display_names": ["青岚"]})
        cards = [skill, expert, card("maker", "skill", "创建和维护技能"),
                 card("deploy", "skill", "创建并部署静态网站")]
        for task, expected in (
            ("用青岚技能创建一个新的技能", ["mist-skill"]),
            ("请调用「青岚」专家提炼思考框架", ["mist"]),
            ("用思维顾问帮我提炼一个人的思考框架", ["mist"]),
            ("用 mist-skill 技能创建一个新的技能", ["mist-skill"]),
            ("用 @mist-skill 创建一个新的技能", ["mist-skill"]),
            ("不要用青岚技能，只检查错别字", []),
            ("修改青岚山游记里的错字", []),
        ):
            with self.subTest(task=task):
                self.assertEqual([c.id for c in resolve_task(task, cards).selected], expected)
        for request in ("用青瓷鲸技能创建一个新技能", "用青岚技能创建一个新技能"):
            duplicate = replace(skill, id="mist-2")
            plan = resolve_task(request, cards + [duplicate])
            self.assertEqual(plan.selected, ())
            self.assertIn("青瓷鲸" if "青瓷鲸" in request else "青岚", str(plan.missing))

    def test_negative_and_quoted_mentions_cannot_become_selectors(self):
        cards = [card("ink-pen", "skill", "去除文本中的 AI 写作痕迹"),
                 card("other", "skill", "Includes ink-pen as an optional editing step.")]
        for task in ("不要用 ink-pen，只检查错别字", "请别使用 @ink-pen，去掉 AI 写作痕迹",
                     "只翻译“请用 ink-pen 润色一下文稿”这句话", "Don't use @ink-pen."):
            with self.subTest(task=task):
                self.assertEqual(resolve_task(task, cards).selected, ())
        plan = resolve_task("不要使用 @other，改用 @ink-pen", cards)
        self.assertEqual([c.id for c in plan.selected], ["ink-pen"])

    def test_cross_platform_frontmatter_retains_names_and_multiline_purpose(self):
        source = """---
displayName:
  zh: "青岚"
  en: Mist
profession:
  zh: 写作顾问
description: '整理文字。

  触发词：「青岚」「写作」。' # metadata
description_zh: 创作内容
---
display_name: unrelated
"""
        for body in (source, source.replace("\n", "\r\n")):
            with self.subTest(crlf="\r" in body):
                fields = package_metadata(body)
                self.assertIn("「青岚」", fields["description"])
                self.assertEqual(fields["displayName"], {"zh": "青岚", "en": "Mist"})
                self.assertEqual(fields["profession"]["zh"], "写作顾问")
                self.assertNotIn("display_name", fields)
                self.assertNotIn("triggers", fields)
        self.assertNotIn("description", package_metadata("---\ndescription: 'open\nversion: 1\n---\n'"))
