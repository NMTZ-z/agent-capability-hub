"""Public Resolver behavior for a cross-language task with a misleading result."""
from dataclasses import replace
import unittest

from ach.registry.models import Capability, VerifiedMaintainerCapability
from ach.resolver import resolve_task


class MultilingualPurposeTests(unittest.TestCase):
    def setUp(self):
        self.feedback = VerifiedMaintainerCapability(
            id="feedback-analyst", type="expert", name="User feedback analyst",
            description="Analyze and synthesize user feedback to prioritize product improvements.",
            asset_path=".review-choice-library/entries/experts/feedback-analyst",
            trust_level="reviewed", compatibility={"read_only_mcp": True, "read_only_mcp_scope": "universal"},
            source_metadata={"admission_kind": "review_choice_v1", "purpose_evidence": {"fields": ["description"]},
                             "purpose_descriptions": ["Analyze and synthesize user feedback to prioritize product improvements."]},
        )
        self.essay = VerifiedMaintainerCapability(
            id="exam-grader", type="skill", name="英语考试作文评分",
            description="可追溯的英语考试作文评分工具，提供中文作文反馈并保留评分依据。",
            asset_path=".review-choice-library/entries/skills/exam-grader",
            trust_level="reviewed", compatibility={"read_only_mcp": True, "read_only_mcp_scope": "universal"},
            source_metadata={"admission_kind": "review_choice_v1", "purpose_evidence": {"fields": ["description"]},
                             "purpose_descriptions": ["可追溯的英语考试作文评分工具，提供中文作文反馈并保留评分依据。"]},
        )

    def test_everyday_chinese_distinguishes_supplied_text_from_tools_and_titles(self):
        def acquired(ident, name, description, kind="skill"):
            return VerifiedMaintainerCapability(
                id=ident, type=kind, name=name, description=description,
                asset_path=f".review-choice-library/entries/{kind}s/{ident}",
                trust_level="reviewed", compatibility={"read_only_mcp": True, "read_only_mcp_scope": "universal"},
                source_metadata={"admission_kind": "review_choice_v1", "purpose_evidence": {"fields": ["description"]},
                                 "purpose_descriptions": [description]},
            )

        minutes = acquired("minutes-method", "会议纪要提取专家",
                           "Summarize a meeting and extract action items and decisions from meeting notes.", "expert")
        editor = acquired("text-style-method", "Text style",
                          "Remove signs of AI-generated writing from text. Use when editing or reviewing text to make it sound more natural and human-written.")
        stock = acquired("market-tools", "市场数据", "股市行情工具，支持从文件加载或保存。")
        crm = acquired("visit-log", "CRM 助手", "会议信息、记录与待办录入、按负责人筛选客户拜访。", "expert")
        mail = acquired("mail-tool", "邮件助手", "给同事发邮件、关注邮件标题与正文。")
        assets = [minutes, editor, stock, crm, mail]
        cases = (
            ("把刚才开会聊的内容理一理，分开写已经拍板的事、谁负责做什么。", ["minutes-method"]),
            ("帮我把白榆试运行的会后记录整理一下：列出最后定的事、分工和待议事项。", ["minutes-method"]),
            ("把刚才开会聊的内容理一理。顺便润色这段通知。", ["minutes-method", "text-style-method"]),
            ("整理刚才会议内容。顺便给同事发邮件。", ["minutes-method", "mail-tool"]),
            ("我想特别整理这份会议纪要，把决定单独列出来。", ["minutes-method"]),
            ("请别再整理这份会议纪要。", []),
            ("请别再整理这份会议纪要顺便把这段通知润色一下。", ["text-style-method"]),
            ("帮我整理这段会议记录。原文如下：预算还没定。顺便润色这段通知。", ["minutes-method"]),
            ("请看看这段通知。原文：请整理会议纪要并提取行动项。", []),
            ("请把这段通知改得自然、简洁，保留时间和数字。用文件工具保存为 Markdown。", ["text-style-method"]),
            ("这段内部通知说得太绕，帮我润色成自然一点的同事口吻。", ["text-style-method"]),
            ("请把这段通知里‘原文：预算’改得自然一些。", ["text-style-method"]),
            ("请把「会议纪要」四个字原样写进文件名。", []),
            ("帮我把现成的会议纪要发给同事，正文保持原样。", ["mail-tool"]),
            ("草木与自然风景很漂亮，帮我想想晚上怎么炒青菜。", []),
        )
        for task, expected in cases:
            with self.subTest(task=task):
                self.assertEqual([v.id for v in resolve_task(task, assets, agent="lingxi").selected], expected)

    def test_user_feedback_selects_expert_instead_of_exam_writing(self):
        task = "请把多渠道的用户反馈归类成主题，区分高频问题和个别意见，给出能追溯到原始反馈的改进优先级。"

        plan = resolve_task(task, [self.feedback, self.essay], agent="codex")

        self.assertEqual([item.id for item in plan.selected], ["feedback-analyst"])

    def test_translating_feedback_does_not_select_an_analysis_expert(self):
        for task in (
            "将用户反馈翻译成英文",
            "请把客户的意见翻译成英文",
            "把用户反馈翻译成英文，不要归类分析。",
            "不需要分析用户反馈，请翻译成英文。",
            "分析用户调研报告，但请先把客户反馈翻译成英文。",
            "整理用户反馈，逐条翻译成英文。",
            "用户反馈需要做主题归纳，但本次只翻译成英文。",
            "这些用户反馈很重要，归纳这份行业报告的主题。",
            "客户反馈要匿名处理，归纳这个会议纪要。",
            "不做分析用户反馈，请翻译成英文。",
            "不进行用户反馈分析，只翻译英文。",
        ):
            with self.subTest(task=task):
                plan = resolve_task(task, [self.feedback], agent="codex")
                self.assertEqual(plan.selected, ())

    def test_exam_writing_feedback_still_selects_exam_grader(self):
        plan = resolve_task("请批改英语考试作文并给出评分反馈", [self.feedback, self.essay], agent="codex")
        self.assertEqual([item.id for item in plan.selected], ["exam-grader"])

    def test_customer_feedback_analysis_matches_english_purpose(self):
        for task in ("归纳客户的反馈，提取高频问题", "把用户反馈归类分析，不要翻译。",
                     "分析用户反馈，但只处理前三项。", "分析用户反馈，但只把前10条翻译成英文。"):
            with self.subTest(task=task):
                plan = resolve_task(task, [self.feedback], agent="codex")
                self.assertEqual([item.id for item in plan.selected], ["feedback-analyst"])

    def test_traceability_as_an_action_still_matches(self):
        capability = VerifiedMaintainerCapability(
            id="source-auditor", type="expert", name="来源审计",
            description="可追溯的数据来源审计工具，追溯原始记录与来源。",
            asset_path=".review-choice-library/entries/experts/source-auditor",
            trust_level="reviewed", compatibility={"read_only_mcp": True, "read_only_mcp_scope": "universal"},
            source_metadata={"admission_kind": "review_choice_v1", "purpose_evidence": {"fields": ["description"]},
                             "purpose_descriptions": ["可追溯的数据来源审计工具，追溯原始记录与来源。"]},
        )
        plan = resolve_task("追溯原始记录的来源", [capability], agent="codex")
        self.assertEqual([item.id for item in plan.selected], ["source-auditor"])

    def test_generated_intent_does_not_count_as_an_explicit_capability_id(self):
        capability = VerifiedMaintainerCapability(
            id="user-feedback-analysis", type="skill", name="英语考试作文评分",
            description="英语考试作文批改工具",
            asset_path=".review-choice-library/entries/skills/user-feedback-analysis",
            trust_level="reviewed", compatibility={"read_only_mcp": True, "read_only_mcp_scope": "universal"},
            source_metadata={"admission_kind": "review_choice_v1", "purpose_evidence": {"fields": ["description"]},
                             "purpose_descriptions": ["英语考试作文批改工具"]},
        )
        self.assertEqual(resolve_task("归纳用户反馈中的高频问题", [capability], agent="codex").selected, ())
        explicit = resolve_task("请使用 user-feedback-analysis", [capability], agent="codex")
        self.assertEqual([item.id for item in explicit.selected], ["user-feedback-analysis"])

        formal = Capability(
            id="@user-feedback-analysis", type="skill", name="英语考试作文评分",
            description="英语考试作文批改工具", asset_path="library/skills/exam-grader",
            trust_level="reviewed", compatibility={"read_only_mcp": True, "read_only_mcp_scope": "universal"},
        )
        self.assertEqual(resolve_task("归纳用户反馈中的高频问题", [formal], agent="codex").selected, ())
        explicit_formal = resolve_task("请使用 @user-feedback-analysis", [formal], agent="codex")
        self.assertEqual([item.id for item in explicit_formal.selected], ["@user-feedback-analysis"])
        unrelated = replace(formal, name="作文批改")
        self.assertEqual(resolve_task("归纳用户反馈，用英语输出", [unrelated], agent="codex").selected, ())
        unrelated = replace(unrelated, id="user-feedback-analysis")
        self.assertEqual(resolve_task("归纳用户反馈，用英语输出", [unrelated], agent="codex").selected, ())

    def test_explicit_traceability_matches_a_traceable_source_auditor(self):
        capability = VerifiedMaintainerCapability(
            id="trace-auditor", type="expert", name="来源审计",
            description="可追溯的数据来源审计工具。",
            asset_path=".review-choice-library/entries/experts/trace-auditor",
            trust_level="reviewed", compatibility={"read_only_mcp": True, "read_only_mcp_scope": "universal"},
            source_metadata={"admission_kind": "review_choice_v1", "purpose_evidence": {"fields": ["description"]},
                             "purpose_descriptions": ["可追溯的数据来源审计工具。"]},
        )
        plan = resolve_task("请给这个流程增加可追溯能力", [capability], agent="codex")
        self.assertEqual([item.id for item in plan.selected], ["trace-auditor"])


if __name__ == "__main__":
    unittest.main()
