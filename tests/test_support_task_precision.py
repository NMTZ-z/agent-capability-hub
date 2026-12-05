"""Task domains and recipients through the public Resolver interface."""
import unittest
from dataclasses import asdict

from ach.registry.models import Capability
from ach.resolver import resolve_task
from tests.test_english_purpose_precision import card


class SupportTaskPrecisionTests(unittest.TestCase):
    def setUp(self):
        self.cards = [
            card("customer-support-expert", "expert", "Guide customer support and service workflows."),
            card("support-ticket-triage", "skill", "Manage customer support tickets and issues."),
            card("rail-ticket-booking", "skill", "Buy train tickets and manage rail journeys."),
            card("chat-app", "skill", "Help with instant messaging."),
            card("issue-tracker", "skill", "Manage software issues in repositories."),
            card("notes-app", "skill", "Manage personal notes."),
            card("pages-deploy", "skill", "Support deployment of websites to GitHub Pages."),
            card("shopping-assistant", "skill", "Support shopping recommendations."),
            card("book-co-creator", "expert", "Write and edit books."),
            card("team-ops", "skill", "Manage team operations."),
            card("book-author", "expert", "Help write a book with its author."),
            card("model-trainer", "expert", "Train machine learning models."),
        ]

    def selected(self, task):
        return {item.id for item in resolve_task(task, self.cards, agent="codex").selected}

    def test_customer_support_selects_its_purpose_without_generic_tools(self):
        self.assertEqual(self.selected("Help me handle customer support tickets."),
                         {"customer-support-expert", "support-ticket-triage"})

    def test_the_same_purpose_gate_applies_to_formal_capabilities(self):
        formal = [Capability(**(asdict(item) | {
            "asset_path": f"library/{item.type}s/{item.id}", "source_metadata": {},
        })) for item in self.cards]
        plan = resolve_task("Help me handle customer support tickets.", formal, agent="codex")
        self.assertEqual({item.id for item in plan.selected},
                         {"customer-support-expert", "support-ticket-triage"})

    def test_a_shared_chinese_politeness_word_is_not_domain_evidence(self):
        items = self.cards + [card("support-pages", "skill", "Support website deployment.")]
        formal = [Capability(**(asdict(item) | {
            "asset_path": f"library/{item.type}s/{item.id}", "source_metadata": {},
            "description": "请按说明使用。 " + item.description,
        })) for item in items]
        plan = resolve_task("请处理 customer support tickets。", formal, agent="codex")
        self.assertEqual({item.id for item in plan.selected},
                         {"customer-support-expert", "support-ticket-triage"})

    def test_support_issues_require_more_than_generic_management_words(self):
        self.assertEqual(self.selected("Manage customer support issues."),
                         {"customer-support-expert", "support-ticket-triage"})

    def test_the_rule_generalizes_to_other_task_domains(self):
        examples = [
            ("Help me manage software bug reports.", [
                card("bug-triage", "skill", "Manage software bug reports and repository issues."),
                card("medical-report", "skill", "Manage medical reports and patient records."),
            ], {"bug-triage"}),
            ("Manage financial invoices and vendor payments.", [
                card("vendor-invoices", "skill", "Process vendor invoices and payment schedules."),
                card("medical-payments", "skill", "Handle medical payments."),
            ], {"vendor-invoices"}),
        ]
        for task, capabilities, expected in examples:
            with self.subTest(task=task):
                plan = resolve_task(task, capabilities, agent="codex")
                self.assertEqual({item.id for item in plan.selected}, expected)

    def test_a_recipient_team_is_separate_from_the_requested_operation(self):
        for task in (
            "Book train tickets for a customer support team.",
            "Please help me book train tickets for the customer support department.",
            "Do not handle customer support tickets; just book a train ticket.",
        ):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task), {"rail-ticket-booking"})
        self.assertEqual(self.selected("Handle customer support tickets for a rail team."),
                         {"customer-support-expert", "support-ticket-triage"})

    def test_two_requested_operations_remain_distinct_from_the_recipient(self):
        task = "Handle customer support tickets and book train tickets for a customer support team."
        self.assertEqual(self.selected(task),
                         {"customer-support-expert", "support-ticket-triage", "rail-ticket-booking"})

    def test_a_generic_workflow_can_take_its_domain_from_the_recipient(self):
        self.assertEqual(self.selected("Manage a workflow for a customer support team."),
                         {"customer-support-expert", "support-ticket-triage"})

    def test_explicit_ids_and_unmatched_tasks_keep_their_public_behavior(self):
        self.assertEqual(self.selected("Use chat-app."), {"chat-app"})
        self.assertEqual(self.selected("Use team-ops."), {"team-ops"})
        self.assertEqual(self.selected("Calculate solar panel azimuth."), set())

    def test_recipient_handling_transfers_to_other_operations(self):
        hotel = card("hotel-reservations", "skill", "Reserve hotel rooms.")
        plan = resolve_task("Book hotel rooms for a customer support team.", self.cards + [hotel], agent="codex")
        self.assertEqual({item.id for item in plan.selected}, {"hotel-reservations"})
        self.assertEqual(self.selected("Help me write a book."), {"book-author"})

    def test_a_generic_creation_verb_does_not_hide_a_specific_document_type(self):
        items = [card("pdf-maker", "skill", "Generate designed PDF documents."),
                 card("course-maker", "skill", "Create online courses.")]
        for task in ("Create a PDF.", "Please help me make a PDF."):
            with self.subTest(task=task):
                plan = resolve_task(task, items, agent="codex")
                self.assertEqual({item.id for item in plan.selected}, {"pdf-maker"})

    def test_each_requested_operation_supplies_its_own_domain_evidence(self):
        pdf = card("pdf-maker", "skill", "Generate designed PDF documents.")
        expected = {"pdf-maker", "customer-support-expert", "support-ticket-triage"}
        for task in (
            "Create a PDF and handle customer support tickets.",
            "Create a PDF; handle customer support tickets.",
            "Create a PDF\nHandle customer support tickets.",
        ):
            with self.subTest(task=task):
                plan = resolve_task(task, self.cards + [pdf], agent="codex")
                self.assertEqual({item.id for item in plan.selected}, expected)

    def test_generic_request_tags_cannot_bypass_the_same_purpose_gate(self):
        from dataclasses import replace
        unrelated = replace(card("website-deployer", "skill", "Deploy websites."), tags=("help", "manage"))
        for asset in (unrelated, Capability(**(asdict(unrelated) | {
                "asset_path": "library/skills/website-deployer", "source_metadata": {}}))):
            with self.subTest(source=type(asset).__name__):
                plan = resolve_task("Help me manage customer support tickets.", [asset], agent="codex")
                self.assertEqual(plan.selected, ())

    def test_operation_splitting_does_not_revive_negated_followups(self):
        pdf = card("pdf-maker", "skill", "Generate designed PDF documents.")
        plan = resolve_task("Do not book train tickets and handle customer support tickets; create a PDF.",
                            self.cards + [pdf], agent="codex")
        self.assertEqual({item.id for item in plan.selected}, {"pdf-maker"})

    def test_an_explicit_acronym_survives_a_mixed_language_project_name(self):
        pdf = card("pdf-maker", "skill", "Generate PDF documents.")
        for asset in (pdf, Capability(**(asdict(pdf) | {
                "asset_path": "library/skills/pdf-maker", "source_metadata": {}}))):
            with self.subTest(source=type(asset).__name__):
                plan = resolve_task("请把 ACH 项目总纲整理成 PDF 文件。", [asset], agent="codex")
                self.assertEqual({item.id for item in plan.selected}, {"pdf-maker"})


if __name__ == "__main__":
    unittest.main()
