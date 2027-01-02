"""Public synthetic controls for routing one operation at a time."""
from dataclasses import replace
import unittest

from ach.resolver import resolve_task
from ach.semantic import SearchCandidate, rank_search
from tests.test_english_purpose_precision import card


def selected(task, *cards):
    return [r.id for r in resolve_task(task, cards).selected]


def found(task, *cards):
    return [r.capability.id for r in rank_search(task, [SearchCandidate(c, False) for c in cards], 5)]


class OperationRankingTests(unittest.TestCase):
    def test_generic_overlap_cannot_win_on_type_order(self):
        for broad, narrow in (("expert", "skill"), ("skill", "expert"), ("workflow", "expert")):
            with self.subTest(broad=broad):
                cards = [card("birch", broad, "Study grain porosity and zirconia stability."),
                         card("zirconia-probe", narrow, "Map zirconia grain porosity."),
                         card("willow", "skill", "Study rivers.")]
                task = "map zirconia grain porosity stability"
                for options in (cards, cards[::-1]):
                    plan = resolve_task(task, options)
                    self.assertEqual([r.id for r in plan.selected], ["zirconia-probe"])
                    self.assertIn(("birch", "stronger_purpose"), [(r.id, r.reason) for r in plan.rejected])

    def test_two_correlated_words_are_not_a_cross_type_exemption(self):
        cards = [card("birch", "expert", "Measure zirconia stability."),
                 card("zirconia-probe", "skill", "Map zirconia grain porosity.")]
        cards.extend(card(f"river-{i}", "skill", "Study river basins.") for i in range(20))
        self.assertEqual(selected("zirconia grain stability", *cards), ["zirconia-probe"])
        self.assertEqual(selected("zirconia grain stability，另外请用 @birch", *cards), ["birch", "zirconia-probe"])

    def test_similarly_supported_choices_keep_display_order(self):
        skill = card("zirconia-probe", "skill", "Map zirconia grain porosity.")
        expert = card("birch", "expert", "Study grain porosity and zirconia stability.")
        self.assertEqual(selected("zirconia grain stability", skill, expert, card("leaf", "skill", "Study rivers.")),
                         ["birch", "zirconia-probe"])

    def test_secondary_modifier_cannot_erase_a_confirmed_anchor(self):
        target = card("zirconia-project", "skill", "Evaluate zirconia impurities.")
        task = "zirconia project metrics"
        self.assertIn(target.id, found(task, target))
        self.assertEqual(selected(task, target), [target.id])
        self.assertFalse(selected(task, replace(target, tags=["context:petrology"])))
        self.assertFalse(selected(task, replace(target, catalog_status="suspended")))

    def test_only_a_useful_term_can_be_the_rare_anchor(self):
        weak = card("project", "expert", "Project milestones.")
        self.assertFalse(selected("project metrics please", weak))
        self.assertFalse(selected("zirconia project metrics", card("zirconia-project", "skill", "Read project notes.")))


class EditingScopeTests(unittest.TestCase):
    def setUp(self):
        self.cards = [card("hazel", "skill", "Remove signs of AI-generated writing from text."),
                      card("pine", "expert", "分析数据并制作图表。")]

    def test_protected_facts_do_not_cancel_the_requested_edit(self):
        for task in (
            "这份发言稿有点 AI 腔，别动核心数据，帮忙揉成平时聊天那样自然的话",
            "不要改原数字，把这段讲稿顺成同事之间说话的口吻",
            "这份致辞有机器味，金额别动，写得像平常聊天一样",
            "这篇文稿不要改写原来的数据，帮我把措辞改得自然点",
            "请别动图表，润色一下这份发言稿",
            "这段演讲稿读着像机器写的，别删数字，顺成大白话",
            "这份稿子别改数据帮忙揉成口语一点的版本",
        ):
            with self.subTest(task=task):
                self.assertEqual(selected(task, *self.cards), ["hazel"])

    def test_no_positive_action_or_explicit_edit_veto(self):
        for task in (
            "这份文稿有机器味，别改核心数据",
            "这篇稿子不要润色", "发言稿有 AI 腔，但别改写", "这篇文章不用改动，保持原样",
            "文稿的机器味很明显，无需处理", "不要润色这段发言稿", "这段话不要改成聊天口吻",
            "什么叫把稿子顺成聊天的口气？", "把讲稿揉成大白话是什么意思？",
            "逐字照抄“把致辞揉成聊天的口吻”", "请原样输出：“这段文稿顺成日常聊天的语气”",
            "别动原数字，发言稿照旧", "把这块面团揉成圆球", "聊聊天吧",
        ):
            with self.subTest(task=task):
                self.assertFalse(selected(task, *self.cards))

    def test_forbidden_edit_is_not_restored_by_a_protected_field(self):
        for task in ("这个稿子别动数字，也别润色", "发言稿有机器味，不要改写，原话保留",
                     "这份讲稿不要动原数字，也不用顺成聊天的口吻"):
            with self.subTest(task=task):
                self.assertFalse(selected(task, *self.cards))

    def test_excluded_edit_preserves_another_request(self):
        translator = card("elm", "skill", "Translate text into English.")
        self.assertEqual(selected("文稿不要润色，另外帮我翻译成英文", *self.cards, translator), ["elm"])

    def test_diagnosis_does_not_implicitly_rewrite_even_with_literal_overlap(self):
        editor = card("rose", "skill", "去除文稿中的 AI 腔和机器味，改成自然口语。")
        for task in ("发言稿有 AI 腔，但别改写", "这份文稿有机器味，数字别动",
                     "稿子改得挺自然了，不需要再改写", "AI 腔是什么？", "这篇稿子有 AI 腔，保持原样",
                     "只照抄这句话：“帮我把文稿改得自然一点”"):
            with self.subTest(task=task):
                self.assertFalse(selected(task, editor))

    def test_colloquial_continuation_inherits_only_the_protected_draft(self):
        editor = card("coral", "skill", "Remove signs of AI-generated writing from text.")
        for task in ("这段话口气像机器，别改数据，再帮我顺成平时聊天的口吻。",
                     "发言稿有机器味，别删数字，然后把它揉成平时说话的样子。"):
            with self.subTest(task=task):
                self.assertEqual(selected(task, editor), ["coral"])

    def test_intensifier_and_copy_instruction_have_different_scope(self):
        editor = card("pearl", "skill", "Remove signs of AI-generated writing from text.")
        self.assertEqual(selected("请特别润色一下这篇稿子", editor), ["pearl"])
        for task in ("把这句话照抄下来：“润色一下发言稿”", "原样照抄这段话：“把讲稿顺成口语”",
                     "请逐字抄录：“帮忙润色一下这篇文章”"):
            with self.subTest(task=task):
                self.assertFalse(selected(task, editor))


class ContentChannelTests(unittest.TestCase):
    def test_content_channels_isolate_despite_matching_subjects(self):
        for requested, declared, other in (
            ("抖音", "Douyin", "快手"), ("小红书", "Xiaohongshu", "微信公众号"),
            ("B站", "Bilibili", "视频号"), ("微博", "Weibo", "知乎"),
            ("微信公众号", "WeChat Official Account", "微信视频号"),
            ("YouTube", "YouTube", "TikTok"),
        ):
            with self.subTest(requested=requested):
                target = replace(card("ochre", "skill", "管理账号运营与内容排期。"), name=declared + " 策划")
                wrong = card("cyan", "expert", other + "账号运营、内容排期与短视频推广。")
                task = f"帮忙看看{requested}账号运营和内容排期"
                self.assertEqual(selected(task, wrong, target), [target.id])
                self.assertNotIn(wrong.id, found(task, wrong, target))
                self.assertFalse(selected(task, wrong))

    def test_only_affirmative_primary_statements_bind_a_channel(self):
        wrong = card("cyan", "expert", "快手账号运营。示例：抖音账号运营方案。")
        neutral = card("gold", "skill", "账号运营与内容排期。示例：快手运营。")
        task = "抖音账号运营和内容排期"
        self.assertEqual(selected(task, wrong, neutral), ["gold"])

    def test_multi_channel_capability_is_not_excluded(self):
        method = card("teal", "skill", "管理视频号和快手的账号运营及内容排期。")
        self.assertEqual(selected("视频号账号运营及内容排期", method), ["teal"])

    def test_platform_scope_is_local_to_the_step_and_explicit_names_win(self):
        a = card("juniper", "skill", "抖音账号运营。")
        b = card("cedar", "expert", "快手账号运营与短视频选题。")
        self.assertEqual(selected("先查抖音账号运营，另外帮我看快手账号运营", a, b), ["cedar", "juniper"])
        self.assertEqual(selected("用 @cedar 分析抖音账号", a, b), ["cedar"])

    def test_negated_channel_is_not_a_second_destination(self):
        a = card("juniper", "skill", "抖音账号运营。")
        b = card("cedar", "expert", "快手账号运营与短视频选题。")
        for task in ("别做快手账号运营，只看抖音账号运营", "抖音账号运营，不做快手", "不是快手，是抖音账号运营"):
            with self.subTest(task=task):
                self.assertEqual(selected(task, a, b), ["juniper"])

    def test_bare_platform_does_not_invent_an_operation(self):
        item = card("douyin-desk", "skill", "Plan an editorial calendar for Douyin.")
        for task in ("什么是抖音", "今天在抖音看到朋友了", "请原样复述“抖音账号运营”"):
            with self.subTest(task=task):
                self.assertFalse(selected(task, item))

    def test_shared_bilingual_headings_do_not_learn_an_alias_from_a_concept(self):
        a = replace(card("reed", "skill", "账号运营与排期。"), name="Orchard 抖音")
        b = replace(card("fern", "expert", "微博账号运营。"), name="Orchard 微博")
        self.assertEqual(selected("看看抖音账号运营与排期", a, b), ["reed"])
        self.assertNotIn("fern", found("抖音账号运营与排期", a, b))

    def test_negative_selector_cannot_be_lost_as_a_channel_clause(self):
        method = replace(card("douyin-studio", "skill", "账号运营及内容排期。"), name="抖音工坊")
        self.assertFalse(selected("不要用抖音工坊技能，另外请用 @douyin-studio", method))

    def test_english_channel_action_with_chinese_request(self):
        option = card("reed", "skill", "Douyin account management and editorial calendar.")
        other = card("fern", "expert", "Weibo account management and editorial calendar.")
        self.assertEqual(selected("抖音账号运营和内容排期", option, other), ["reed"])
