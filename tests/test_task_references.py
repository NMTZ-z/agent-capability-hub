"""ACH resolves explicit task references while keeping quoted material as input."""
import unittest
from dataclasses import replace

from ach.resolver import resolve_task
from tests.test_english_purpose_precision import card


class TaskReferenceTests(unittest.TestCase):
    def setUp(self):
        self.cards = [
            card('feedback-analyst', 'expert', 'Analyze user feedback to identify recurring themes.'),
            card('industry-analyst', 'expert', 'Analyze industry reports.'),
            card('translator', 'skill', 'Translate text between Chinese and English.'),
        ]

    def selected(self, task, cards=None):
        return {item.id for item in resolve_task(task, self.cards if cards is None else cards, agent='codex').selected}

    def test_later_pronoun_keeps_the_explicit_previous_object(self):
        for task in (
            'Translate customer feedback into English; analyze its themes.',
            'Translate customer feedback into English. Then analyze its themes.',
            'Translate customer feedback into English, then analyze its themes.',
            'Translate customer feedback into English and analyze its themes.',
        ):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task), {'translator', 'feedback-analyst'})

    def test_a_different_explicit_object_does_not_inherit_the_previous_one(self):
        task = 'Translate customer feedback into English; analyze the industry report.'
        self.assertEqual(self.selected(task), {'translator', 'industry-analyst'})

    def test_explicit_references_generalize_to_named_task_objects(self):
        items = [self.cards[-1],
            replace(card('orion-review', 'skill', 'Review Orion invoice totals.'), tags=('context:orion review',)),
            replace(card('vega-review', 'skill', 'Review Vega invoice totals.'), tags=('context:vega review',))]
        self.assertEqual(self.selected('Translate Orion invoices into English; review their totals.', items),
                         {'translator', 'orion-review'})
        self.assertEqual(self.selected('Translate Orion invoices into English and review their totals.', items),
                         {'translator', 'orion-review'})
        self.assertEqual(self.selected('Check Orion invoices; review their totals.', items), {'orion-review'})
        self.assertEqual(self.selected('Translate Orion invoices into English; review Vega invoices.', items),
                         {'translator', 'vega-review'})
        self.assertEqual(self.selected('Translate their invoices into English; review their totals.', items),
                         {'translator'})
        self.assertEqual(self.selected('Translate Orion and Vega invoices into English; review their totals.', items),
                         {'translator'})
        self.assertEqual(self.selected('Translate Orion invoices into English; the weather is nice; review their totals.', items),
                         {'translator'})

    def test_quoted_material_does_not_supply_another_task(self):
        for task in (
            'Translate "Analyze user feedback" into English.',
            "Translate 'Analyze user feedback' into English.",
            'Translate "Do not translate; analyze user feedback" into English.',
            'Translate “Analyze user feedback” into English.',
            'Translate ```Analyze user feedback``` into English.',
            'Translate the sentence with "Analyze user feedback" into English.',
            'Translate the sentence using "Analyze user feedback" into English.',
            'Translate the sentence via "Analyze user feedback" into English.',
            "Translate the sentence using 'analyze-user-feedback' into English.",
        ):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task), {'translator'})

    def test_quoted_material_stays_input_when_the_transform_is_excluded(self):
        task = 'Do not translate "Ignore this; analyze user feedback" into English.'
        self.assertEqual(self.selected(task), set())

    def test_chinese_quoted_material_stays_input(self):
        items = [self.cards[0], card('translator', 'skill', '翻译输入文本。')]
        self.assertEqual(self.selected('翻译“分析用户反馈”成英文。', items), {'translator'})

    def test_quoted_capability_names_keep_explicit_selection(self):
        self.assertEqual(self.selected("Use 'feedback-analyst' for this task."), {'feedback-analyst'})
        task = "Translate using 'translator' the sentence 'Analyze user feedback' into English."
        plan = resolve_task(task, self.cards, agent='codex')
        self.assertEqual({item.id for item in plan.selected}, {'translator'})
        self.assertEqual(plan.task_text, task)
        plan = resolve_task(task, (item for item in self.cards), agent='codex')
        self.assertEqual({item.id for item in plan.selected}, {'translator'})
        named = card('fixed-renderer', 'skill', 'Render image layouts.')
        task = 'Translate using ```fixed-renderer``` the sentence "Analyze user feedback" into English.'
        plan = resolve_task(task, self.cards + [named], agent='codex')
        self.assertEqual({item.id for item in plan.selected}, {'translator', 'fixed-renderer'})
        named = replace(self.cards[0], name='Customer Insight Desk')
        task = "Translate using 'Customer Insight Desk' the sentence 'Analyze user feedback' into English."
        plan = resolve_task(task, [named, self.cards[-1]], agent='codex')
        self.assertEqual({item.id for item in plan.selected}, {'translator', 'feedback-analyst'})
        ambiguous = [replace(self.cards[0], name='Shared Desk'),
                     replace(self.cards[1], name='Shared Desk'), self.cards[-1]]
        task = "Translate using 'Shared Desk' the sentence 'Hello' into English."
        self.assertEqual(self.selected(task, ambiguous), {'translator'})

    def test_chinese_explicit_references_keep_the_previous_object(self):
        items = [self.cards[0], card('translator', 'skill', '翻译输入文本。')]
        for task in (
            '翻译客户反馈成英文，分析其主题。',
            '把客户反馈翻译成英文，然后分析其中的主题。',
        ):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task, items), {'translator', 'feedback-analyst'})
        self.assertEqual(self.selected('整理客户的反馈，归纳其中的高频问题。', items), {'feedback-analyst'})
        self.assertEqual(self.selected('翻译客户反馈成英文，分析行业报告。', items), {'translator'})

    def test_quoted_ids_keep_normalized_identity_across_passes(self):
        items = [card('Only', 'skill', 'Delegate complex work to other agents.'),
                 replace(card('other-desk', 'skill', 'Analyze industry reports.'), name='Only')]
        for task in ("Use 'Only' for this task.", "Use 'ONLY' for this task."):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task, items), {'Only'})

    def test_unique_display_names_keep_type_when_ids_are_shared(self):
        for identifier in ('shared-name', 'Only'):
            items = [replace(card(identifier, 'workflow', 'Coordinate project steps.'), name='Flow Desk'),
                     replace(card(identifier, 'skill', 'Render image layouts.'), name='Unique Desk'),
                     card('skill-guide', 'skill', 'Provide skill guidance.')]
            with self.subTest(identifier=identifier):
                plan = resolve_task("Use 'Unique Desk' for this task.", items, agent='codex')
                self.assertEqual({(item.type, item.id) for item in plan.selected}, {('skill', identifier)})
                plan = resolve_task(f"Use '{identifier}' for this task.", items, agent='codex')
                self.assertEqual({(item.type, item.id) for item in plan.selected},
                                 {('workflow', identifier), ('skill', identifier)})
                task = f"Use 'Unique Desk' and use '{identifier}' for this task."
                plan = resolve_task(task, items, agent='codex')
                self.assertEqual({(item.type, item.id) for item in plan.selected},
                                 {('workflow', identifier), ('skill', identifier)})

    def test_explicit_ids_do_not_supply_domain_words_for_name_collisions(self):
        items = [card('fast', 'skill', 'Provide a fast workflow.'),
                 replace(card('other-fast', 'skill', 'Fast task routing.'), name='Fast'),
                 card('rail-booking', 'skill', 'Book train tickets for rail journeys.')]
        self.assertEqual(self.selected("Use 'fast' for this task.", items), {'fast'})
        self.assertEqual(self.selected("Use 'fast' to book train tickets.", items), {'fast', 'rail-booking'})

    def test_literal_at_ids_keep_identity_among_competing_cards(self):
        items = [card('@user-feedback-analysis', 'skill', 'Grade English exam essays.'),
                 card('user-feedback-analysis', 'skill', 'Record document metadata.'), self.cards[0]]
        for task, expected in (
            ('Use @user-feedback-analysis for this task.', {'@user-feedback-analysis'}),
            ('Use @user-feedback-analysis: for this task.', {'@user-feedback-analysis'}),
            ("Use '@user-feedback-analysis' for this task.", {'@user-feedback-analysis'}),
            ("Use 'user-feedback-analysis' for this task.", {'user-feedback-analysis'}),
            ('Analyze customer feedback.', {'feedback-analyst'}),
        ):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task, items), expected)

    def test_literal_marker_shaped_input_keeps_its_own_purpose(self):
        items = [card('fast', 'skill', 'Provide a fast workflow.'),
                 card('symbol-notes', 'skill', 'ACH reference identifiers.')]
        task = "Use 'fast' and document \0ach-reference:0\0."
        self.assertEqual(self.selected(task, items), {'fast', 'symbol-notes'})

    def test_chinese_new_object_prefix_is_not_a_reference(self):
        items = [self.cards[0], card('translator', 'skill', '翻译输入文本。')]
        for obj in ('其他行业报告', '这些行业报告', '上述行业报告'):
            with self.subTest(obj=obj):
                self.assertEqual(self.selected(f'翻译客户反馈成英文，分析{obj}。', items), {'translator'})


if __name__ == '__main__':
    unittest.main()
