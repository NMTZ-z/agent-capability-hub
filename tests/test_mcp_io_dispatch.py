"""The installed MCP dispatcher must keep disk-backed tools off its loop."""
import asyncio
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from ach.review_choice_library import ReviewChoiceLibrary
from ach.server.mcp_server import create_server


class McpIoDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_library_search_does_not_hold_the_mcp_event_loop(self):
        try:
            from mcp.server.fastmcp import FastMCP
        except ImportError:
            self.skipTest("MCP SDK unavailable")

        loop_thread = threading.get_ident()
        calls = []
        with tempfile.TemporaryDirectory(dir="/private/tmp") as temp:
            server = create_server(Path(temp))
            self.assertIsInstance(server, FastMCP)
            original = ReviewChoiceLibrary.search

            def record_thread(*args, **kwargs):
                calls.append(threading.get_ident())
                return original(*args, **kwargs)

            with patch.object(ReviewChoiceLibrary, "search", record_thread):
                result = await asyncio.wait_for(
                    server.call_tool("search_capabilities", {"query": "test"}),
                    timeout=5,
                )
        self.assertTrue(result)
        self.assertEqual(len(calls), 1)
        self.assertNotEqual(calls[0], loop_thread)
