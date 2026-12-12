"""Public MCP projections are small without losing a path to the full evidence."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from ach.server.mcp_server import create_server
from ach.resolver import resolve_task
from tests.test_english_purpose_precision import card
from tests.test_mcp_server import fake_mcp_modules, write_formal_asset


class ResponseDetailTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK not installed")
    def test_wire_text_and_structured_discovery_are_equivalent_without_pretty_printing(self):
        from mcp.shared.memory import create_connected_server_and_client_session

        async def exercise():
            async with create_connected_server_and_client_session(create_server(self.root)) as session:
                for name, args in (("search_capabilities", {"query": "html"}),
                                   ("resolve_task", {"task_text": "Generate HTML landing pages."})):
                    with self.subTest(tool=name):
                        result = await session.call_tool(name, args)
                        self.assertFalse(result.isError)
                        text, = result.content
                        data = result.structuredContent
                        self.assertTrue(data.get("items") or data.get("selected"))
                        self.assertEqual(json.loads(text.text), data)
                        self.assertEqual(text.text, json.dumps(data, ensure_ascii=False, separators=(",", ":")))
                        full = await session.call_tool(name, {**args, "detail": "full"})
                        self.assertFalse(full.isError)
                        self.assertEqual(json.loads(full.content[0].text), full.structuredContent)
        asyncio.run(exercise())

    def test_long_task_is_matched_whole_but_not_echoed_whole_in_summary(self):
        task = ("Background material. " * 1200) + " Use @brief"
        compact = self.tools["resolve_task"](task)
        full = self.tools["resolve_task"](task, detail="full")
        self.assertEqual([item["id"] for item in compact["selected"]], ["brief"])
        self.assertEqual(full["task_text"], task)
        self.assertTrue(compact["task_text_truncated"])
        self.assertLess(len(compact["task_text"]), 600)
        self.assertEqual(compact["selected"][0]["next_call"], full["selected"][0]["next_call"])

    def test_misspellings_suggest_only_eligible_typed_names_without_reading(self):
        editor = card("humanizer", "skill", "Make prose more natural.")
        hidden = replace(editor, id="humanizr-alt", trust_level="blocked")
        homonym = replace(editor, type="expert", id="humanizerr")
        maker = replace(card("mist", "skill", "Build reusable methods."), name="明镜")
        for task, expected in (("用 humanizr 技能润色文稿", "humanizer"),
                               ("用明境技能整理一下", "mist"), ("@humanizr", "humanizer")):
            with self.subTest(task=task):
                result = resolve_task(task, [editor, hidden, homonym, maker]).to_dict()
                self.assertFalse(result["selected"])
                self.assertTrue(result["missing"])
                self.assertEqual(result["suggestions"][0]["id"], expected)
                self.assertTrue(all("next_call" not in row and row["id"] != hidden.id
                                    for row in result["suggestions"]))
                if "技能" in task:
                    self.assertTrue(all(row["type"] == "skill" for row in result["suggestions"]))
        self.assertFalse(resolve_task("不要用 @humanizr", [editor]).to_dict().get("suggestions"))
        self.assertFalse(resolve_task("分析今日的天气", [editor]).to_dict().get("suggestions"))

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        write_formal_asset(self.root, "skills", "brief", ["html"])
        asset = self.root / "library/skills/brief"
        (asset / "BODY.md").write_text("Body material " * 1000)
        manifest = asset / "manifest.toml"
        manifest.write_text(manifest.read_text().replace(
            "landing pages.", "landing pages. " + "Extra detail. " * 500))
        modules = dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), fake_mcp_modules()))
        with patch.dict(sys.modules, modules):
            self.tools = create_server(self.root).tools

    def test_default_search_has_a_short_body_free_card_and_detail_path(self):
        search = self.tools["search_capabilities"]
        result = search("html")
        self.assertLess(len(json.dumps(result)), 1500)
        card, = result["items"]
        self.assertEqual(card["description"], "Generate HTML landing pages.")
        self.assertNotIn("source_metadata", card)
        self.assertEqual(card["readiness"], "ready")
        step = card["next_call"]
        self.assertEqual(step["tool"], "get_capability_card")
        detail = self.tools[step["tool"]](**step["arguments"])
        self.assertIn("Extra detail.", detail["description"])
        self.assertEqual(detail["id"], card["id"])
        self.assertIn("source_metadata", search("html", detail="full")["items"][0])
        with self.assertRaises(ValueError):
            search("html", detail="raw")

    def test_large_requirements_are_marked_and_source_cannot_self_declare_a_review(self):
        manifest = self.root / "library/skills/brief/manifest.toml"
        dependencies = [f"dependency-{i}" for i in range(3000)]
        manifest.write_text(manifest.read_text().replace(
            "[compatibility]", "dependencies = " + json.dumps(dependencies) + "\n[compatibility]") +
            '\n[source_metadata.review]\nprimary_conclusion = "user_supplied_claim"\n')
        modules = dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), fake_mcp_modules()))
        with patch.dict(sys.modules, modules):
            tools = create_server(self.root).tools
        summary, = tools["search_capabilities"]("html")["items"]
        self.assertNotIn("review_status", summary)
        selected, = tools["resolve_task"]("@brief")["selected"]
        for row in (summary, selected):
            self.assertLess(len(json.dumps(row)), 3000)
            self.assertEqual(row["detail_required"]["dependencies"], len(dependencies))
        full = tools["get_capability_card"]("brief", "skill")
        self.assertEqual(full["dependencies"], dependencies)
        self.assertEqual(tools["resolve_task"]("@brief", detail="full")["selected"][0]["dependencies"],
                         dependencies)

    def test_compact_plan_preserves_read_steps_and_explains_real_score(self):
        resolve = self.tools["resolve_task"]
        task = "Generate HTML landing pages."
        plan = resolve(task)
        self.assertEqual(len(plan["selected"]), 1)
        selected, = plan["selected"]
        self.assertGreater(selected["score"], 0)
        self.assertEqual(selected["rank_in_type"], 1)
        full = resolve(task, detail="full")
        self.assertLess(len(json.dumps(plan, ensure_ascii=False)), len(json.dumps(full, ensure_ascii=False)))
        self.assertFalse(selected["execution_authorized"])
        self.assertEqual(selected["read_binding"], full["selected"][0]["read_binding"])
        self.assertEqual(selected["next_call"], full["selected"][0]["next_call"])
        step = selected["next_call"]
        read = self.tools[step["tool"]](**step["arguments"])
        self.assertEqual(read["id"], selected["id"])
        with self.assertRaises(ValueError):
            resolve(task, detail="raw")
