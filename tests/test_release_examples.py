import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from ach.cli import main


class ReleaseExamplesTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "demo"
        self.cli("demo")

    def cli(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["--root", str(self.root), *args])
        self.assertEqual(code, 0, output.getvalue())
        return json.loads(output.getvalue())

    def test_index_and_read_body(self):
        self.assertEqual(self.cli("index")["indexed"], 2)
        item = self.cli("inspect", "meeting-summary-demo", "--type", "skill")
        self.assertTrue(item["body"].startswith("# Meeting summary demo"))

    def test_meeting_query_selects_only_relevant_skill(self):
        result = self.cli("resolve", "Summarize meeting notes and action items")
        self.assertEqual([x["id"] for x in result["selected"]], ["meeting-summary-demo"])

    def test_chinese_meeting_task_uses_the_offline_example(self):
        result = self.cli("resolve", "帮我把会议记录整理成会议纪要，列出决定和行动项")
        self.assertEqual([x["id"] for x in result["selected"]], ["meeting-summary-demo"])

    def test_project_query_selects_only_relevant_expert(self):
        result = self.cli("resolve", "Write a project brief with goals scope and milestones")
        self.assertEqual([x["id"] for x in result["selected"]], ["project-brief-demo"])

    def test_unrelated_query_reports_gap(self):
        result = self.cli("resolve", "Compute orbital mechanics for a satellite trajectory")
        self.assertEqual(result["selected"], [])
        self.assertTrue(result["missing"])

    def test_demo_is_repeatable_and_refuses_to_replace_a_changed_file(self):
        self.assertEqual(len(self.cli("demo")["examples"]), 2)
        p = self.root / "library/skills/meeting-summary-demo/SKILL.md"
        p.write_text("# Local notes")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(["--root", str(self.root), "demo"]), 1)
        self.assertEqual(p.read_text(), "# Local notes")

    def test_unreviewed_fixture_is_not_selected(self):
        p = self.root / "library/skills/meeting-summary-demo/manifest.toml"
        p.write_text(p.read_text().replace('trust_level = "reviewed"', 'trust_level = "unreviewed"'))
        result = self.cli("resolve", "Summarize meeting notes and action items")
        self.assertEqual(result["selected"], [])
        self.assertTrue(any(x["reason"] == "not_formal_or_unreviewed" for x in result["rejected"]))
