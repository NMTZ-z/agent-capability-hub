import unittest

from ach.registry.models import Capability
from ach.resolver import resolve_task


class LegacyResolverContextTests(unittest.TestCase):
    def test_formal_capability_matches_combined_weak_project_and_risk_cues(self):
        project_shepherd = Capability(
            id="risk-review",
            type="expert",
            name="project-shepherd",
            description="为跨团队项目拆解范围、依赖、资源、风险、里程碑和沟通计划，提供当前对话内的交付保障建议。",
            asset_path="library/experts/risk-review",
            tags=["项目计划", "风险"],
            domains=["productivity"],
            trust_level="reviewed",
        )
        task = "帮我检查项目计划中的关键假设，逐项追问风险和退出条件。"

        plan = resolve_task(task, [project_shepherd])

        self.assertEqual([item.id for item in plan.selected], ["risk-review"])

    def test_project_or_risk_alone_and_body_only_terms_do_not_establish_context(self):
        project_shepherd = Capability(
            id="risk-review",
            type="expert",
            name="project-shepherd",
            description="为跨团队项目拆解范围、依赖、资源、风险、里程碑和沟通计划，提供当前对话内的交付保障建议。",
            body="假设 风险 退出条件",
            asset_path="library/experts/risk-review",
            tags=["项目计划", "风险"],
            domains=["productivity"],
            trust_level="reviewed",
        )
        body_only = Capability(
            id="body-only",
            type="expert",
            name="通用顾问",
            description="通用建议。",
            body="项目计划 风险 假设",
            asset_path="library/experts/body-only",
            trust_level="reviewed",
        )

        self.assertEqual(resolve_task("项目进度如何安排？", [project_shepherd]).selected, ())
        self.assertEqual(resolve_task("检查健康风险", [project_shepherd]).selected, ())
        self.assertEqual(resolve_task("检查项目计划假设风险", [body_only]).selected, ())

    def test_duplicate_or_nfkc_equivalent_weak_tags_count_once(self):
        for tags, task in (
            (["风险", "风险"], "检查健康风险"),
            (["plan", "ｐｌａｎ"], "Review the plan"),
        ):
            with self.subTest(tags=tags):
                candidate = Capability(
                    id="weak-cue-review",
                    type="expert",
                    name="project-shepherd",
                    description="为跨团队项目拆解范围、依赖、资源、风险、里程碑和沟通计划，提供当前对话内的交付保障建议。",
                    asset_path="library/experts/weak-cue-review",
                    tags=tags,
                    trust_level="reviewed",
                )

                self.assertEqual(resolve_task(task, [candidate]).selected, ())

    def test_unreviewed_capability_remains_rejected(self):
        candidate = Capability(
            id="api-review",
            type="expert",
            name="API contract reviewer",
            description="Review API contracts and test edge cases.",
            asset_path="library/experts/api-review",
            tags=["api", "testing"],
            trust_level="unreviewed",
        )

        plan = resolve_task("Review API contract test cases", [candidate])

        self.assertEqual(plan.selected, ())
        self.assertTrue(any(item.reason == "not_formal_or_unreviewed" for item in plan.rejected))

    def test_review_choice_body_does_not_supply_task_context(self):
        for admission_kind in ("review_choice_v1", "review_choice_version_v1"):
            with self.subTest(admission_kind=admission_kind):
                candidate = Capability(
                    id="review-choice",
                    type="expert",
                    name="通用顾问",
                    description="通用建议。",
                    body="项目计划 风险 假设",
                    asset_path="library/experts/review-choice",
                    trust_level="user_selected_unreviewed",
                    source_metadata={
                        "admission_kind": admission_kind,
                        "purpose_evidence": {"fields": ["description"]},
                        "purpose_descriptions": ["通用建议。"],
                    },
                )

                self.assertEqual(resolve_task("检查项目计划假设和风险", [candidate]).selected, ())


if __name__ == "__main__":
    unittest.main()
