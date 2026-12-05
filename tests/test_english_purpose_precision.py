"""English task precision through the public Resolver interface."""
import unittest
from ach.registry.models import VerifiedMaintainerCapability
from ach.resolver import resolve_task


def card(identifier, kind, description):
    return VerifiedMaintainerCapability(
        id=identifier, type=kind, name=identifier, description=description,
        asset_path=f".review-choice-library/entries/{kind}s/{identifier}",
        trust_level="reviewed", compatibility={"read_only_mcp": True, "read_only_mcp_scope": "universal"},
        source_metadata={"admission_kind": "review_choice_v1", "purpose_evidence": {"fields": ["description"]},
                         "purpose_descriptions": [description]},
    )


class EnglishPurposePrecisionTests(unittest.TestCase):
    def setUp(self):
        self.cards = [
            card("feedback-synthesis-analyst", "expert", "Expert in collecting, analyzing, and synthesizing user feedback from multiple channels to extract actionable product insights."),
            card("brazil-company-query", "expert", "Analyze Brazilian company registry data."),
            card("exam-preparation-planner", "expert", "Prioritize a preparation plan for exams."),
            card("group-manager", "expert", "Group software team work into projects."),
            card("accounts-payable-agent", "expert", "Handle recurring payments and invoices."),
            card("customer-support-expert", "expert", "Advise customer service teams."),
            card("translator", "skill", "Translate text between Chinese and English."),
            card("english-exam-writing-reviewer", "skill", "Review English exam essays and give writing feedback."),
            card("course-creator", "skill", "Create courses according to user needs."),
            card("agent-team-orchestration", "skill", "Review agent team configurations."),
            card("content-ops", "skill", "Review social media content."),
            card("zoom-out", "skill", "Give advice by looking at the bigger picture."),
            card("theme-builder", "skill", "Create interface themes."),
            card("customer-tools", "skill", "Provide customer communication tools."),
        ]

    def selected(self, task):
        return [item.id for item in resolve_task(task, self.cards, agent="codex").selected]

    def test_english_translation_does_not_select_analysis_essay_or_courses(self):
        for task in ("Translate user feedback into English.", "Translate customer feedback into English.",
                     "Translate customer comments into English."):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task), ["translator"])

    def test_explicit_english_analysis_still_selects_feedback_expert(self):
        for task in (
            "Analyze user feedback and prioritize product improvements.",
            "Analyze feedback from users and prioritize product improvements.",
            "Synthesize user comments into themes and rank recurring issues.",
            "Group feedback from users by recurring themes.",
            "Cluster customer feedback into themes.",
            "Synthesize comments from customers into themes.",
        ):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task), ["feedback-synthesis-analyst"])

    def test_english_essay_still_selects_essay_grader(self):
        selected = self.selected("Review my English exam essay and give feedback.")
        self.assertIn("english-exam-writing-reviewer", selected)
        self.assertNotIn("agent-team-orchestration", selected)
        self.assertNotIn("content-ops", selected)
        self.assertNotIn("zoom-out", selected)

    def test_english_translation_with_negated_analysis(self):
        for task in (
            "Do not analyze user feedback; translate it into English.",
            "Do not analyze or prioritize user feedback; translate it into English.",
            "Do not analyze user feedback or summarize it; translate it into English.",
            "Do not analyze user feedback but translate it into English.",
            "Do not group user feedback; translate it into English.",
        ):
            with self.subTest(task=task):
                self.assertEqual(self.selected(task), ["translator"])

    def test_plural_cluster_does_not_imply_kubernetes(self):
        manager = card("k8s-cluster-manager", "skill", "Manage Kubernetes clusters.")
        ambiguous = resolve_task("Group clusters into teams.", [manager], agent="codex")
        self.assertEqual(ambiguous.selected, ())
        explicit = resolve_task("Review Kubernetes cluster health.", [manager], agent="codex")
        self.assertEqual([item.id for item in explicit.selected], ["k8s-cluster-manager"])

    def test_customer_support_remains_discoverable(self):
        support = card("customer-support-specialist", "expert", "Advise on customer service.")
        plan = resolve_task("Help me handle customer support tickets.", [support], agent="codex")
        self.assertEqual([item.id for item in plan.selected], ["customer-support-specialist"])
        plan = resolve_task("Do not translate customer feedback; help me handle customer support tickets.",
                            [support, next(item for item in self.cards if item.id == "translator")], agent="codex")
        self.assertEqual([item.id for item in plan.selected], ["customer-support-specialist"])


if __name__ == "__main__":
    unittest.main()
