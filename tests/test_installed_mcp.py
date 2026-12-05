"""Real stdio admission across processes using only self-authored test assets."""
import asyncio
import importlib.util
import importlib.metadata
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from tests.test_reviewed_library import clean_review


@unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK not installed")
class InstalledMcpTests(unittest.TestCase):
    def test_first_run_guide_and_source_inventory_are_discoverable_over_stdio(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def probe(root):
            environment = {k: v for k, v in os.environ.items() if k not in {"PYTHONHOME", "PYTHONPATH"}}
            parameters = StdioServerParameters(command=sys.executable,
                args=["-I", "-m", "ach", "--root", str(root), "serve", "--transport", "stdio"], env=environment)
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    self.assertIn('list_source_packages', {tool.name for tool in tools.tools})
                    wire = (await session.call_tool('get_package_import_contract', {})).model_dump(by_alias=True)
                    self.assertFalse(wire.get('isError'))
                    contract = wire['structuredContent']
                    review_shape = contract["response_contract"]
                    self.assertEqual(review_shape["facet_fields"], ["reason", "evidence"])
                    self.assertEqual(set(review_shape["facet_shape"]), {"reason", "evidence"})
                    self.assertEqual(review_shape["facet_shape"]["evidence"], [review_shape["evidence"]])
                    self.assertEqual(review_shape["list_item_fields"]["quality_notes"],
                                     ["issue", "guidance", "evidence"])
                    self.assertEqual(review_shape["list_item_fields"]["usage_limits"],
                                     ["scope", "constraint", "reason", "evidence"])
                    self.assertEqual(review_shape["list_item_fields"]["limitations"], "string")
                    wire_text = wire["content"][0]["text"]
                    self.assertLess(wire_text.index('"facet_shape"'), wire_text.index('"onboarding_guide"'))
                    self.assertLess(wire_text.index('"list_item_fields"'), wire_text.index('"onboarding_guide"'))
                    self.assertTrue(contract['instance']['import_state_absent'])
                    self.assertEqual(contract['instance']['data_root'], str(root))
                    self.assertIn('全部 Skill', contract['onboarding_guide'])
                    self.assertIn('只有完成审核并准入的独立包才能作为指导读取', contract['onboarding_guide'])
                    self.assertFalse((root / '.package-inbox').exists())
        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(probe(Path(temporary) / 'fresh'))

    def test_batch_review_persists_across_real_stdio_sessions(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def journey(root, archive):
            environment = {k: v for k, v in os.environ.items() if k not in {"PYTHONHOME", "PYTHONPATH"}}
            parameters = StdioServerParameters(command=sys.executable,
                args=["-I", "-m", "ach", "--root", str(root), "serve", "--transport", "stdio"],
                env=environment)

            async def call(session, tool, arguments):
                result = await session.call_tool(tool, arguments)
                wire = result.model_dump(by_alias=True)
                self.assertFalse(wire.get("isError"), str(result))
                structured = wire.get("structuredContent")
                if structured is not None:
                    return structured["result"] if set(structured) == {"result"} else structured
                for block in result.content:
                    if getattr(block, "text", None):
                        return json.loads(block.text)
                self.fail("tool returned no text JSON")

            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    contract = await call(session, "get_package_import_contract", {})
                    profile = await call(session, "get_recommended_profile", {})
                    self.assertTrue(profile["packages"])
                    prepared = await call(session, "prepare_workbuddy_library", {"source_directory": str(archive)})
                    self.assertEqual(prepared["total"], 2)
                    rows = []
                    for item in prepared["items"]:
                        packet = await call(session, "get_package_review_request", {"import_id": item["import_id"]})
                        self.assertEqual(packet["response_contract"], contract["response_contract"])
                        self.assertLess(list(packet).index("response_contract"), list(packet).index("files"))
                        record = clean_review(packet)
                        facet = record["facets"]["purpose_and_completeness"]
                        evidence = facet["evidence"]
                        record["quality_notes"] = [{
                            "issue": "The guide does not specify what to do with missing amounts.",
                            "guidance": "Keep missing amounts unspecified.",
                            "evidence": evidence,
                        }]
                        record["usage_limits"] = [{
                            "scope": "Input",
                            "constraint": "Use only supplied notes.",
                            "reason": "The guide limits the task to supplied notes.",
                            "evidence": evidence,
                        }]
                        rows.append({"import_id": item["import_id"], "record": record})
                    facet = rows[0]["record"]["facets"]["purpose_and_completeness"]
                    facet["reasoning"] = facet.pop("reason")
                    rejected = await call(session, "submit_package_review", rows[0])
                    self.assertEqual(rejected["status"], "needs_review")
                    self.assertFalse(rejected["formal_library_entry"])
                    self.assertIn("facets.purpose_and_completeness.reason", " ".join(rejected["issues"]))
                    facet["reason"] = facet.pop("reasoning")
                    citations = facet["evidence"]
                    facet["evidence"] = citations[0]
                    rejected = await call(session, "submit_package_review", rows[0])
                    self.assertEqual(rejected["status"], "needs_review")
                    self.assertFalse(rejected["formal_library_entry"])
                    self.assertIn("facets.purpose_and_completeness.evidence must be a nonempty list",
                                  " ".join(rejected["issues"]))
                    facet["evidence"] = citations
                    admitted = await call(session, "submit_package_reviews", {"records": rows})
                    self.assertEqual([r["status"] for r in admitted], ["admitted", "admitted"])
            # Exiting the first client stops its server; this is a distinct process.
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    for kind, ident, body in [("skill", "numbers", "SKILL.md"), ("expert", "notes", "PLAYBOOK.md")]:
                        result = await call(session, "read_reviewed_capability", {"capability_id": ident, "capability_type": kind})
                        plural = "skills" if kind == "skill" else "experts"
                        self.assertEqual(result["body"], (archive / plural / ident / body).read_text())
                        self.assertFalse(result["execution_authorized"])
                    repeated = await call(session, "prepare_workbuddy_library", {"source_directory": str(archive)})
                    self.assertEqual(repeated["admitted"], 2)
                    self.assertTrue(all(item["review_reused"] for item in repeated["items"]))

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            archive = base / "snapshot"
            for plural, ident, body in [("skills", "numbers", "SKILL.md"), ("experts", "notes", "PLAYBOOK.md")]:
                source = archive / plural / ident
                source.mkdir(parents=True)
                (source / body).write_text("# Supplied notes\nSummarize supplied notes and retain all numbers.\n")
            asyncio.run(journey(base / "empty-home", archive))

    def test_installed_http_contract_on_loopback(self):
        import socket
        import subprocess
        import time
        # SDK 2 uses httpx2 and two transport streams; SDK 1 uses httpx
        # and exposes an additional session accessor. Reuse installed deps.
        sdk_major = int(importlib.metadata.version("mcp").split(".")[0])
        if sdk_major >= 2:
            import httpx2 as httpx
        else:
            import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        with tempfile.TemporaryDirectory() as temporary:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            environment = {k: v for k, v in os.environ.items() if k not in {"PYTHONHOME", "PYTHONPATH"}}
            with tempfile.TemporaryFile(mode="w+") as log:
                process = subprocess.Popen([sys.executable, "-I", "-m", "ach", "--root", temporary,
                    "serve", "--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(port)],
                    env=environment, stdout=log, stderr=log)
                try:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        if process.poll() is not None:
                            log.seek(0)
                            self.fail("HTTP server exited: " + log.read())
                        try:
                            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                                break
                        except OSError:
                            time.sleep(0.05)
                    else:
                        self.fail("HTTP server did not bind loopback")

                    async def probe():
                        # This is explicitly localhost; external proxies are irrelevant
                        # and can require unrelated optional SOCKS dependencies.
                        async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
                            async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as streams:
                                read, write = streams[:2]
                                async with ClientSession(read, write) as session:
                                    await session.initialize()
                                    response = await session.call_tool("get_capability_read_contract", {})
                                    wire = response.model_dump(by_alias=True)
                                    self.assertFalse(wire.get("isError"))
                                    contract = wire["structuredContent"]
                                    self.assertEqual(contract["contract_version"], "2.0.0")
                    asyncio.run(probe())
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=10)
