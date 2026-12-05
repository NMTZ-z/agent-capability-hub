"""Explicitly excluded operations must not establish Resolver relevance."""
import unittest

from ach.resolver import resolve_task
from tests.test_english_purpose_precision import card


class OperationNegationTests(unittest.TestCase):
    def setUp(self):
        self.cards = [
            card("support-guide", "expert", "Guide customer support and service workflows."),
            card("support-triage", "skill", "Manage customer support tickets and issues."),
            card("rail-booking", "skill", "Book and reserve train tickets."),
            card("translator", "skill", "Translate text between Chinese and English."),
        ]

    def selected(self, task):
        return {item.id for item in resolve_task(task, self.cards, agent="codex").selected}

    def test_excluded_support_operation_does_not_compete_with_translation(self):
        for task in (
            "Do not handle customer support tickets; translate this note into English.",
            "Don't manage customer support issues, translate this note into English.",
            "Never handle customer support tickets but translate this note into English.",
        ):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task), {"translator"})

    def test_excluded_booking_does_not_compete_with_translation(self):
        for task in (
            "Do not book train tickets; translate this note into English.",
            "Don't buy train tickets but translate this note into English.",
            "Never reserve train tickets; translate this note into English.",
        ):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task), {"translator"})

    def test_quantity_and_permission_constraints_preserve_the_operation(self):
        for task, expected in (
            ("Do not book more than 2 train tickets.", "rail-booking"),
            ("Don't handle more than 5 customer support tickets.", "support-guide"),
            ("Do not buy train tickets without approval.", "rail-booking"),
            ("Never manage customer support unless authorized.", "support-guide"),
            ("Do not reserve train tickets before approval.", "rail-booking"),
            ("Do not buy train and bus tickets without approval.", "rail-booking"),
        ):
            with self.subTest(task=task):
                self.assertIn(expected, self.selected(task))

    def test_positive_operations_and_explicit_followups_remain_discoverable(self):
        self.assertIn("support-guide", self.selected("Handle customer support tickets."))
        self.assertIn("rail-booking", self.selected("Reserve train tickets."))
        both = self.selected("Handle customer support tickets and book train tickets.")
        self.assertIn("support-guide", both)
        self.assertIn("rail-booking", both)
        self.assertIn("rail-booking", self.selected("Do not book train tickets; instead reserve train tickets after approval."))

    def test_excluded_operation_alone_has_no_match(self):
        for task in ("Do not handle customer support tickets.", "Never book train tickets."):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task), set())

    def test_explicit_positive_followup_is_outside_the_negative_operation(self):
        for task in (
            "Do not book train tickets and then translate this note into English.",
            "Do not book train tickets and please translate this note into English.",
            "Do not book train tickets and be sure to translate this note into English.",
            "Do not book train tickets\nTranslate this note into English.",
        ):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task), {"translator"})

    def test_later_quantity_limit_cannot_restore_an_excluded_operation(self):
        selected = self.selected("Do not book train tickets and be sure to translate more than 2 sentences into English.")
        self.assertEqual(selected, {"translator"})
        selected = self.selected("Do not book train tickets and translate more than 2 sentences into English.")
        self.assertNotIn("rail-booking", selected)


if __name__ == "__main__":
    unittest.main()
