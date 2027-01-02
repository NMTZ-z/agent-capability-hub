"""Synthetic controls for copy requests, universal opt-outs and operation ranking."""
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from ach.planning import resolve_task_response
from ach.resolver import resolve_task
from tests.test_english_purpose_precision import card
from tests.test_routing_scope import selected


class InstructionScopeTests(unittest.TestCase):
    def setUp(self):
        self.cards = [card("sable", "skill", "Reconcile supplier invoices."),
                      card("topaz", "expert", "Translate text into English.")]

    def test_literal_followed_by_a_demonstrative_and_copy_action(self):
        for label in ("这句话", "这段话", "这句", "这段文字", "该句", "这串字", "下面这行字"):
            for action in ("原样照抄一遍", "逐字输出", "复述一遍", "照抄"):
                with self.subTest(label=label, action=action):
                    task = f"把“发票对账”{label}{action}"
                    self.assertFalse(selected(task, *self.cards))

    def test_copied_material_does_not_become_a_selector_or_an_operation(self):
        for task in ("将「用 @sable」这句话原样照抄", "只复述这句：“用 @sable”",
                     "请逐字抄写该句：『发票对账，另外帮我翻译成英文』",
                     'Repeat "reconcile invoices" verbatim.', "把 `用 @sable` 这串字逐字输出"):
            with self.subTest(task=task):
                plan = resolve_task(task, self.cards)
                self.assertFalse(plan.selected)
                self.assertFalse(plan.suggestions)

    def test_independent_action_outside_a_copy_is_preserved(self):
        task = "把“发票对账”这段文字原样照抄，另外帮我翻译一段话"
        self.assertEqual(selected(task, *self.cards), ["topaz"])

    def test_explicit_opt_out_blocks_named_and_inferred_recommendations(self):
        for policy in ("不要调用任何技能", "不用调用任何技能", "请勿使用任何能力", "无需调用任何工具",
                       "别用任何专家", "不要使用任何工具", "禁止调用任何工作流"):
            for task in (f"帮我发票对账，{policy}", f"{policy}，然后帮我翻译成英文",
                         f"请用 @sable。{policy}", f"{policy}，直接用 @topaz"):
                with self.subTest(task=task):
                    plan = resolve_task(task, self.cards)
                    self.assertFalse(plan.selected)
                    self.assertFalse(plan.suggestions)
                    self.assertFalse(plan.needs_clarification)

    def test_english_opt_out_works_across_punctuation(self):
        for task in ("Reconcile invoices. Do not use any tools.",
                     "DO NOT INVOKE ANY SKILL, translate this note.",
                     "Use 'sable', but don't use any tool.",
                     "Reconcile invoices; never invoke any skills.",
                     "Translate the note. Don’t call any tools."):
            with self.subTest(task=task):
                self.assertFalse(selected(task, *self.cards))

    def test_opt_out_inside_source_material_is_not_an_instruction(self):
        for task in ('Translate "Do not use any tools" into English.',
                     "请翻译“不要调用任何技能”成英文", "翻译成英语，原文：不要使用任何工具",
                     "Translate ```never invoke any skills``` into English."):
            with self.subTest(task=task):
                self.assertEqual(selected(task, *self.cards), ["topaz"])

    def test_specific_exclusion_keeps_other_choices(self):
        for task in ("不要用 @sable，改用 @topaz", "别用 @sable，只翻译成英文",
                     "不要用其他工具，只用 @topaz", "Do not use sable, translate this note into English.",
                     "Use 'topaz', do not use any other tool."):
            with self.subTest(task=task):
                self.assertEqual(selected(task, *self.cards), ["topaz"])

    def test_copy_markers_survive_mixed_punctuation(self):
        for task in ("请把'发票对账'这句话逐字抄写", "请把“发票对账”这句话，原样照抄",
                     "将“发票对账”这句话给我原样输出", "请原样照抄以下内容：“发票对账”",
                     "‘发票对账’该句不要改，逐字照抄"):
            with self.subTest(task=task):
                self.assertFalse(selected(task, *self.cards))

    def test_opt_out_has_no_fallback_call_or_clarification(self):
        with tempfile.TemporaryDirectory() as directory:
            for detail in ("summary", "full"):
                with self.subTest(detail=detail):
                    reply = resolve_task_response(Path(directory), "使用 @unknown，别用任何工具", detail=detail)
                    self.assertEqual(reply["selected"], [])
                    self.assertEqual(reply["continuation"]["state"], "no_match")
                    self.assertIn("Do not invoke", reply["continuation"]["instruction"])
                    self.assertNotIn("next_call", reply["continuation"])
                    self.assertFalse(reply.get("suggestions"))


class EverydayEvidenceTests(unittest.TestCase):
    def test_ordinary_modifiers_do_not_describe_the_domain(self):
        cards = [card("leaf", "expert", "安排日常任务，直接写入维护日志。"),
                 card("fir", "skill", "立刻安排访客，马上记录具体情况，直接交付相关材料。"),
                 card("pine", "skill", "主要情况与具体方式都通过表格记录。")]
        for task in ("马上安排给我搬家，直接过来", "直接安排人来扫院子",
                     "具体情况你看着办，立刻替我去拿药", "相关方式你定，顺便去楼下开门",
                     "主要情况，相关方式，直接安排", "请直接安排一下"):
            with self.subTest(task=task):
                self.assertFalse(selected(task, *cards))

    def test_no_spurious_pairs_across_daily_modifiers(self):
        for modifiers in ("直接安排", "立刻安排", "具体情况", "主要方式", "相关情况"):
            method = card("chalk", "skill", modifiers + "由项目日志统一记录。")
            with self.subTest(modifiers=modifiers):
                self.assertFalse(selected(f"请{modifiers}帮忙把花盆挪到门口", method))

    def test_calendar_itinerary_and_task_objects_remain_actionable(self):
        cards = [card("violet", "skill", "Schedule meetings on a calendar."),
                 card("teal", "skill", "Plan a business travel itinerary."),
                 card("jade", "skill", "任务跟踪，安排巡检进度与待办事项。")]
        for task, expected in (("马上安排下周一的会议", "violet"), ("直接给出差安排个行程", "teal"),
                               ("把下周巡检的待办任务和进度安排一下", "jade")):
            with self.subTest(task=task):
                self.assertEqual(selected(task, *cards), [expected])


class FieldMarginTests(unittest.TestCase):
    def setUp(self):
        self.broad = card("birch", "expert", "Study grain porosity and zirconia stability.")
        self.narrow = card("zirconia-probe", "skill", "Map zirconia grain porosity.")
        self.background = [card("willow", "skill", "Study rivers."), card("balsa", "expert", "Model glaciers.")]

    def test_title_and_multiple_spans_can_win_below_old_specialist_cutoff(self):
        for general, specific in (("expert", "skill"), ("skill", "expert"), ("workflow", "skill")):
            broad = replace(self.broad, type=general)
            narrow = replace(self.narrow, type=specific)
            for order in ([broad, narrow], [narrow, broad]):
                with self.subTest(general=general, specific=specific):
                    plan = resolve_task("zirconia grain porosity", order + self.background)
                    self.assertEqual([s.id for s in plan.selected], [narrow.id])
                    self.assertIn((broad.id, "stronger_purpose"), [(r.id, r.reason) for r in plan.rejected])

    def test_other_steps_and_explicit_requests_keep_their_slots(self):
        options = [self.broad, self.narrow, *self.background]
        for task in ("zirconia grain porosity，另外请用 @birch", "用 @birch 和 @zirconia-probe"):
            with self.subTest(task=task):
                self.assertEqual(selected(task, *options), ["birch", "zirconia-probe"])

    def test_unavailable_winner_never_suppresses_a_valid_alternative(self):
        suspended = replace(self.narrow, catalog_status="suspended")
        self.assertEqual(selected("zirconia grain porosity", self.broad, suspended, *self.background), ["birch"])

    def test_moderate_title_evidence_needs_both_a_clear_lead_and_a_strong_score(self):
        options = [self.broad, self.narrow, *self.background]
        for task, cards in (("zirconia grain porosity stability", options),
                            ("zirconia grain porosity", options[:-1])):
            with self.subTest(task=task):
                self.assertEqual(selected(task, *cards), ["birch", "zirconia-probe"])
