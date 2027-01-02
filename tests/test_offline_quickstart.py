"""Run all documented CLI snippets and verify the local MCP read-back path."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest

from ach import __version__


DOC = Path(__file__).parents[1] / "docs" / "quickstart-offline.md"


class OfflineQuickstartTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ach-quickstart-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name) / "empty-data"
        self.root.mkdir()
        (Path(self.temporary.name) / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        self.python = sys.executable
        self.environment = {
            key: value for key, value in os.environ.items()
            if key not in {"PYTHONHOME", "PYTHONPATH", "PYTEST_ADDOPTS", "PYTEST_DISABLE_PLUGIN_AUTOLOAD"}
        }
        self.environment["PYTHONDONTWRITEBYTECODE"] = "1"
        self.environment["TMPDIR"] = self.temporary.name

    def run_process(self, *args):
        return subprocess.run(
            list(args), check=True, capture_output=True, text=True,
            env=self.environment, timeout=30, cwd=self.temporary.name,
        )

    def test_all_shell_examples_run_in_a_fresh_root(self):
        text = DOC.read_text(encoding="utf-8")
        snippets = re.findall(r"~~~sh\n(.*?)\n~~~", text, flags=re.DOTALL)
        self.assertEqual(len(snippets), 6)
        result = self.run_process("/bin/sh", "-eu", "-c", "\n".join(snippets))
        version, python, root, output = result.stdout.split("\n", 3)
        self.assertEqual(version, "ach " + __version__)
        self.assertTrue(Path(python).samefile(self.python))
        self.assertEqual(Path(root).parent, Path(self.temporary.name))
        self.assertTrue((Path(root) / "registry" / "capabilities.db").is_file())
        values = []
        while output.strip():
            output = output.lstrip()
            value, end = json.JSONDecoder().raw_decode(output)
            values.append(value)
            output = output[end:]
        demo, hits, implicit, explicit, card, detail = values
        self.assertEqual(len(demo["examples"]), 2)
        self.assertEqual(hits[0]["id"], "meeting-summary-demo")
        for plan in (implicit, explicit):
            self.assertEqual([row["id"] for row in plan["selected"]], ["meeting-summary-demo"])
        self.assertNotIn("body", card)
        self.assertIn("# Meeting summary demo", detail["body"])

    @unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK is not installed")
    def test_documented_mcp_config_connects_and_reads_version_bound_guidance(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        code = re.search(r"~~~toml\n(.*?)\n~~~", DOC.read_text(encoding="utf-8"), flags=re.DOTALL)
        self.assertIsNotNone(code)
        settings = tomllib.loads(code.group(1))
        server = settings["mcp_servers"]["ach_demo"]
        self.assertEqual(server["command"], "/绝对路径/ach/.venv/bin/python")
        args = [item.replace("/绝对路径/ach-quickstart-data", str(self.root))
                for item in server["args"]]
        parameters = StdioServerParameters(
            command=self.python, args=args, env=self.environment,
        )

        async def call(session, name, arguments):
            result = await session.call_tool(name, arguments)
            self.assertFalse(result.isError, str(result.content))
            value = result.structuredContent
            if value is None:
                value = json.loads(next(block.text for block in result.content if hasattr(block, "text")))
            return value["result"] if set(value) == {"result"} else value

        async def verify():
            async with stdio_client(parameters) as (reader, writer):
                async with ClientSession(reader, writer) as session:
                    initialized = await session.initialize()
                    self.assertEqual(initialized.serverInfo.version, __version__)
                    tools = {item.name for item in (await session.list_tools()).tools}
                    self.assertTrue({"get_capability_read_contract", "resolve_task",
                                     "get_capability_card", "read_capability_resource"} <= tools)
                    contract = await call(session, "get_capability_read_contract", {})
                    self.assertEqual(contract["server_version"], __version__)
                    plan = await call(session, "resolve_task", {
                        "task_text": "整理这段会议纪要，列出决定和行动项",
                    })
                    selected, = [item for item in plan["selected"]
                                 if item["id"] == "meeting-summary-demo"]
                    self.assertFalse(selected["execution_authorized"])
                    card = await call(session, "get_capability_card", {
                        "capability_id": selected["id"], "capability_type": "skill",
                    })
                    self.assertNotIn("body", card)
                    step = card["next_call"]
                    self.assertEqual(step["tool"], "read_capability_resource")
                    self.assertEqual(step["arguments"]["read_binding"], selected["read_binding"])
                    page = await call(session, step["tool"], step["arguments"])
                    self.assertTrue(page["body_complete"])
                    self.assertIn("Use only the meeting notes supplied by the user.", page["body"])

        self.run_process(self.python, "-I", "-B", "-m", "ach", "--root", str(self.root), "demo")
        asyncio.run(verify())


if __name__ == "__main__":
    unittest.main()
