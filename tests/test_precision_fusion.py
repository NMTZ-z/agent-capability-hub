"""Open vocabulary cases. All identities and competing methods are synthetic."""
from dataclasses import replace
import unittest

from ach.resolver import resolve_task
from ach.semantic import SearchCandidate, rank_search
from tests.test_english_purpose_precision import card


class EvidenceFusionTests(unittest.TestCase):
    def route(self, query, cards, expected):
        hits = rank_search(query, [SearchCandidate(c, False) for c in cards], 5)
        self.assertIn(expected, [r.capability.id for r in hits])
        plan = resolve_task(query, cards)
        self.assertEqual([r.id for r in plan.selected], [expected])
        return plan.selected[0]

    def test_unique_technical_anchor_requires_title_and_purpose(self):
        named = card("zirconia-probe", "skill", "Measure zirconia grain size.")
        other = card("oxide", "expert", "Measure oxides of metals.")
        query = "这份 zirconia 的读数给瞧瞧"
        self.route(query, [named, other], named.id)
        self.assertFalse(resolve_task(query, [card("zirconia-helper", "skill", "Summarize messages.")]).selected)
        self.assertFalse(resolve_task(query, [replace(named, trust_level="blocked")]).selected)
        self.assertFalse(resolve_task(query, [replace(named, tags=["context:geology"])]).selected)

    def test_frequent_label_cannot_admit_a_whole_cohort(self):
        options = [card(f"batch-{i}", "skill", "Batch utilities for maintenance.") for i in range(15)]
        self.assertFalse(resolve_task("batch 可以帮忙看看吗", options).selected)

    def test_single_modifier_does_not_become_a_domain(self):
        options = [card("free-viewer", "skill", "Free browser interface for form automation."),
                   card("system-plan", "expert", "系统方案与电子工具。")]
        for request in ("免费电子工具帮我处理一下", "帮我开门，免费的就行", "Free help please"):
            with self.subTest(request=request):
                self.assertFalse(resolve_task(request, options).selected)

    def test_long_tail_declaration_handles_both_languages(self):
        for declaration in ("Use when comparing basalt porosity after freeze thaw.",
                            "适用于核对玄武岩冻融后的孔隙率。"):
            with self.subTest(declaration=declaration):
                specialist = card("violet", "skill", "Sample diagnostics. " + declaration)
                query = "Basalt porosity after freeze thaw" if declaration.isascii() else "看看冻融后玄武岩孔隙率"
                self.route(query, [specialist], specialist.id)

    def test_examples_and_disclaimers_never_declare_a_task(self):
        for marker in ("Example:", "Do not use when", "For example,", "Not intended for"):
            item = card("horizon", "skill", "Schedule deliveries. " + marker + " compare basalt porosity.")
            item.source_metadata["review"] = {"remark": "Use when comparing basalt porosity."}
            with self.subTest(marker=marker):
                self.assertFalse(resolve_task("compare basalt porosity", [item]).selected)

    def test_collateral_goal_does_not_hide_specific_operation(self):
        specialist = card("glacier", "skill", "Evaluate microcracks in ceramic turbine blades.")
        specialist = replace(specialist, name="Ceramic turbine microcracks")
        broad = card("general", "expert", "Create charts to visualize data.")
        self.route("Assess ceramic turbine blade microcracks from this chart", [broad, specialist], specialist.id)

    def test_field_quality_can_win_in_either_direction(self):
        for specific, general in (("expert", "skill"), ("skill", "expert")):
            precise = card("quartz", specific, "Calibrate pulse drift in a quartz oscillator.")
            broad = card("pulse", general, "Calibrate pulse readings.")
            with self.subTest(specific=specific):
                self.route("Calibrate pulse drift in a quartz oscillator", [broad, precise], precise.id)

    def test_two_operations_and_explicit_order_remain_grouped(self):
        items = [card("magenta", "skill", "Process sample readings."),
                 card("turquoise", "expert", "Advise on sample readings.")]
        plan = resolve_task("用 @magenta 校准读数，另外请用 @turquoise 解读报告", items)
        self.assertEqual([s.id for s in plan.selected], ["turquoise", "magenta"])

    def test_colloquial_cross_language_retrieval_needs_no_per_item_aliases(self):
        examples = [
            ("这几张发票帮忙对对账", "Reconcile supplier invoices."),
            ("接口那块跑一遍回归", "Run API regression tests."),
            ("这趟出差排个行程", "Plan an itinerary for business travel."),
            ("照片四周多余的裁一下", "Crop photos to the desired frame."),
            ("这段音频加个字幕", "Generate subtitles from audio recordings."),
            ("审批流里卡住的那步提醒一下", "Send reminders for pending approvals."),
            ("租约里提前解约那条过一眼", "Check termination clauses in lease agreements."),
        ]
        cards = [card(f"sample-{i}", "skill", description) for i, (_, description) in enumerate(examples)]
        for i, (query, _) in enumerate(examples):
            with self.subTest(query=query):
                self.route(query, cards, cards[i].id)

    def test_no_action_no_matching(self):
        items = [card("fern", "skill", "Reconcile invoices."),
                 card("violet", "expert", "Run regression tests on APIs.")]
        for text in ("不用给发票对账", "别跑接口回归测试", "什么叫发票对账", "只翻译“发票对账”这四个字",
                     "嗨，今天过得好吗", "帮我开药", "给客厅开窗透气", "请帮我处理一下"):
            with self.subTest(text=text):
                self.assertFalse(resolve_task(text, items).selected)

    def test_rare_anchor_rescues_missing_literal_purpose_score(self):
        options = [card("zirconia-probe", "skill", "Measure zirconia grain size."),
                   card("plain", "expert", "Measure the size of packages.")]
        selected = self.route("Check zirconia readings for this lot", options, "zirconia-probe")
        self.assertIn("rare title term confirmed by purpose", selected.reasons)

    def test_translation_of_a_single_object_is_still_one_signal(self):
        options = [card("iris", "skill", "Reconcile supplier invoices."),
                   card("fern", "skill", "Estimate flood levels.")]
        self.assertFalse(resolve_task("发票 invoice", options).selected)

    def test_declared_trigger_and_acronym_plural(self):
        options = [card("violet", "skill", "Test suite. Use when testing APIs for regressions.")]
        self.route("接口再跑一轮回归", options, "violet")

    def test_verbatim_copy_definition_and_negated_clause_are_not_actions(self):
        item = card("quill", "expert", "Reconcile invoices.")
        for query in ("逐字抄写“发票对账”", "把「发票对账」原样输出", "Quote 'reconcile invoices' verbatim.",
                      "算了，别给发票对账", "发票对账是什么意思", "我只是想知道发票对账什么意思"):
            with self.subTest(query=query):
                self.assertFalse(resolve_task(query, [item]).selected)

    def test_method_remains_ineligible_even_with_strong_field_overlap(self):
        probe = card("ceramic-porosity", "skill", "Check ceramic porosity.")
        for change in (dict(catalog_status="suspended"), dict(compatibility={"codex": False}),
                       dict(tags=["context:geology"]), dict(trust_level="blocked")):
            with self.subTest(change=change):
                self.assertFalse(resolve_task("Check ceramic porosity", [replace(probe, **change)], "codex").selected)

    def test_typed_reference_in_a_sentence_has_priority_in_search_and_resolution(self):
        options = [replace(card("beech", "skill", "Prepare workshop notes."), name="赤松"),
                   replace(card("hazel", "expert", "Prepare handouts for seminars."), name="赤松")]
        for kind, expected in (("专家", "hazel"), ("技能", "beech")):
            with self.subTest(kind=kind):
                q = f"请用赤松{kind}出份讲义"
                self.assertEqual(rank_search(q, [SearchCandidate(c, False) for c in options], 1)[0].capability.id,
                                 expected)
                self.assertEqual([r.id for r in resolve_task(q, options).selected], [expected])

    def test_bilingual_entry_projection_needs_both_heading_and_purpose(self):
        body = "# API Regression Checks\n\nUse when checking an API for regression failures."
        target = replace(card("haze", "skill", "Quality assurance."), body=body)
        self.route("给接口跑一遍回归", [target], target.id)
        noise = replace(target, body="# Quality\n\n## Examples\n" + body.split("\n")[-1])
        self.assertFalse(resolve_task("给接口跑一遍回归", [noise]).selected)

    def test_example_vocabulary_is_not_a_declared_search_trigger(self):
        for suffix in ("Example: compare basalt porosity.", "Do not use when comparing basalt porosity."):
            item = card("sepia", "skill", "Organize notes. " + suffix)
            with self.subTest(suffix=suffix):
                self.assertFalse(rank_search("basalt porosity", [SearchCandidate(item, False)], 5))

    def test_rare_generic_goal_in_a_small_catalog_cannot_displace_four_independent_terms(self):
        target = replace(card("ceramic-blade", "skill", "Evaluate microcracks in ceramic turbine blades."),
                         name="Ceramic turbine microcracks")
        options = [card("chart-plot", "expert", "Create charts to visualize data."), target,
                   card("violet", "skill", "Compare measured brightness.")]
        selected = self.route("Assess ceramic turbine blade microcracks from this chart", options, target.id)
        self.assertTrue(any("matched description" in reason for reason in selected.reasons))
        self.assertTrue(any("catalog support" in reason for reason in selected.reasons))

    def test_contractions_do_not_turn_generic_actions_into_a_topic(self):
        option = card("quill", "skill", "Plan priorities. Use when asked 'let's improve it' or sorting tasks.")
        self.assertFalse(resolve_task("Let's improve it", [option]).selected)

    def test_object_before_a_negated_action_and_quoted_edits(self):
        item = card("onyx", "skill", "Reconcile supplier invoices.")
        for query in ("这张发票不用对账了", "发票我不想对账了", "请给这句话加标点：“发票对账”",
                      "帮我看看这段“发票对账”里的错别字"):
            with self.subTest(query=query):
                self.assertFalse(resolve_task(query, [item]).selected)

    def test_only_one_source_confirms_a_rare_term_despite_secondary_mentions(self):
        target = card("zirconia-probe", "skill", "Measure zirconia grain size.")
        options = [target, card("other", "skill", "Study carbides and zirconia specimens.")]
        options.extend(card(f"river-{i}", "skill", "Study river basins.") for i in range(100))
        self.route("Check zirconia readings for this lot", options, target.id)

    def test_abbreviated_localized_name_can_use_its_paired_english_purpose(self):
        target = card("juniper", "expert", "Optical emission calibration for laboratory instruments.")
        target.source_metadata["profession"] = {"zh": "辉光校准监测员", "en": "Optical emission calibration engineer"}
        self.route("想看看辉光校准监测这块", [target], target.id)
        target.source_metadata["profession"]["en"] = "Financial planner"
        self.assertFalse(resolve_task("想看看辉光校准监测这块", [target]).selected)

    def test_scoped_request_requires_action_and_object_even_across_languages(self):
        recap = card("marigold", "skill", "Prepare a brief synopsis of each video.")
        cutter = card("juniper", "skill", "Cut video footage and add subtitles.")
        query = "请帮我概括一下这段带字幕的视频"
        self.route(query, [recap, cutter], recap.id)
        self.assertFalse(resolve_task(query, [cutter]).selected)

    def test_mixed_script_name_uses_a_complete_word_boundary(self):
        target = card("birch", "expert", "Check the composition of mineral samples.")
        target.source_metadata["display_names"] = ["XRF定量"]
        self.route("能帮忙弄下XRF定量这块吗", [target], target.id)
        self.assertFalse(resolve_task("能帮忙弄下AXRF定量这块吗", [target]).selected)
        target.source_metadata["display_names"] = ["IT助手"]
        self.assertFalse(resolve_task("有没有一个IT助手能来帮忙", [target]).selected)
