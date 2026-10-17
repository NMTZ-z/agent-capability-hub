"""Real stdio admission across processes using only self-authored test assets."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from tests.test_reviewed_library import clean_review


@unittest.skipUnless(importlib.util.find_spec("mcp"), "optional MCP SDK not installed")
class InstalledMcpTests(unittest.TestCase):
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
                self.assertFalse(result.isError, str(result))
                structured = getattr(result, "structuredContent", None)
                if structured is not None:
                    return structured["result"] if set(structured) == {"result"} else structured
                for block in result.content:
                    if getattr(block, "text", None):
                        return json.loads(block.text)
                self.fail("tool returned no text JSON")

            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    profile = await call(session, "get_recommended_profile", {})
                    self.assertTrue(profile["packages"])
                    prepared = await call(session, "prepare_workbuddy_library", {"source_directory": str(archive)})
                    self.assertEqual(prepared["total"], 2)
                    rows = []
                    for item in prepared["items"]:
                        packet = await call(session, "get_package_review_request", {"import_id": item["import_id"]})
                        rows.append({"import_id": item["import_id"], "record": clean_review(packet)})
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
                            async with streamable_http_client(f"http://127.0.0.1:{port}/mcp", http_client=client) as (read, write, _):
                                async with ClientSession(read, write) as session:
                                    await session.initialize()
                                    response = await session.call_tool("get_capability_read_contract", {})
                                    self.assertFalse(response.isError)
                                    contract = response.structuredContent
                                    self.assertEqual(contract["contract_version"], "1.2.0")
                    asyncio.run(probe())
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=10)
