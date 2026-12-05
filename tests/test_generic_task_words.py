"""Request pronouns and quantity modifiers do not establish a task domain."""
import unittest
from dataclasses import asdict

from ach.registry.models import Capability
from ach.resolver import resolve_task
from tests.test_english_purpose_precision import card


class GenericTaskWordTests(unittest.TestCase):
    def test_an_unspecified_request_does_not_choose_a_domain(self):
        items = [card('career-coach', 'expert', 'Work with you to plan a career.'),
                 card('price-scout', 'skill', 'Find shopping deals for you.'),
                 card('package-review', 'skill', 'Review packages before you install them.'),
                 card('school-planner', 'skill', 'We help them plan classroom lessons.')]
        for task in ('Can you help me?', 'Can you help us?', 'Can we help them?', 'Please help me.'):
            with self.subTest(task=task):
                self.assertEqual(resolve_task(task, items, agent='codex').selected, ())

    def test_quantity_modifiers_do_not_supply_another_task_domain(self):
        items = [card('rail-booking', 'skill', 'Book train tickets for rail journeys.'),
                 card('task-delegator', 'skill', 'Delegate complex work to other agents ONLY.')]
        for task in ('Book only 2 train tickets.', 'Book fewer than 3 train tickets.',
                     'Reserve at most 2 train tickets.'):
            with self.subTest(task=task):
                plan = resolve_task(task, items, agent='codex')
                self.assertEqual({item.id for item in plan.selected}, {'rail-booking'})

    def test_a_generic_word_id_needs_an_explicit_selector(self):
        item = card('only', 'skill', 'Delegate complex work to other agents ONLY.')
        formal = Capability(**(asdict(item) | {'asset_path': 'library/skills/only', 'source_metadata': {}}))
        for asset in (item, formal):
            items = [card('rail-booking', 'skill', 'Book train tickets for rail journeys.'), asset]
            for task in ('Book only 2 train tickets.', 'Book train tickets with only 2 seats.',
                         'Book train tickets using only 2 seats.'):
                with self.subTest(task=task, source=type(asset).__name__):
                    plan = resolve_task(task, items, agent='codex')
                    self.assertEqual({item.id for item in plan.selected}, {'rail-booking'})
            for task in ('Use only.', "Use 'only' for this task.", 'Use @only for this task.'):
                with self.subTest(task=task, source=type(asset).__name__):
                    plan = resolve_task(task, items, agent='codex')
                    self.assertEqual({item.id for item in plan.selected}, {'only'})

    def test_formal_cards_use_the_same_request_word_gate(self):
        item = card('lesson-planner', 'skill', 'We help them plan classroom lessons.')
        formal = Capability(**(asdict(item) | {
            'asset_path': 'library/skills/lesson-planner', 'source_metadata': {},
        }))
        self.assertEqual(resolve_task('Can we help them?', [formal], agent='codex').selected, ())

    def test_reflexive_and_exact_quantity_words_cannot_act_as_implicit_ids(self):
        for identifier, task, expected in (
            ('themselves', 'Can they help themselves?', set()),
            ('exactly', 'Book exactly 2 train tickets.', {'rail-booking'}),
        ):
            item = card(identifier, 'skill', 'Coordinate shared work across other agents.')
            formal = Capability(**(asdict(item) | {
                'asset_path': f'library/skills/{identifier}', 'source_metadata': {},
            }))
            for asset in (item, formal):
                with self.subTest(task=task, source=type(asset).__name__):
                    items = [asset, card('rail-booking', 'skill', 'Book train tickets for rail journeys.')]
                    plan = resolve_task(task, items, agent='codex')
                    self.assertEqual({item.id for item in plan.selected}, expected)

    def test_a_generic_purpose_phrase_cannot_override_missing_domain(self):
        item = card('request-helper', 'skill', 'Help me manage this.')
        self.assertEqual(resolve_task('Please help me manage this.', [item], agent='codex').selected, ())

    def test_a_generic_task_word_does_not_choose_a_domain(self):
        items = [card('routing-desk', 'skill', 'Choose a task routing strategy.'),
                 card('website-desk', 'skill', 'Complete website components.'),
                 card('slides-desk', 'skill', 'Finish presentation slides.'),
                 card('reports-desk', 'skill', 'Perform financial report checks.')]
        for task in ('Please help me with this task.', 'Please complete this task.',
                     'Please finish this task.', 'Please perform this task.'):
            with self.subTest(task=task):
                self.assertEqual(resolve_task(task, items, agent='codex').selected, ())

    def test_domain_requests_and_explicit_ids_still_match(self):
        items = [card('career-coach', 'expert', 'Work with you to plan a career.'),
                 card('only', 'skill', 'Delegate complex work to other agents ONLY.')]
        for task, expected in (('Can you help me plan my career?', {'career-coach'}),
                               ('Use only.', {'only'})):
            with self.subTest(task=task):
                plan = resolve_task(task, items, agent='codex')
                self.assertEqual({item.id for item in plan.selected}, expected)


if __name__ == '__main__':
    unittest.main()
