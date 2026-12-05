"""Installed MCP source updates preserve the active version across reconnects."""
import asyncio
import importlib.util
import unittest

from tests import test_source_updates as fixtures
from tests import test_onboarding_mcp as onboarding


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'optional MCP SDK not installed')
class SourceUpdateMcpTests(unittest.TestCase):
    call = onboarding.OnboardingMcpTests.call
    parameters = onboarding.OnboardingMcpTests.parameters

    def test_prepare_is_explicit_and_v1_remains_readable_after_reconnect(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        fixture = fixtures.SourceUpdateTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        v2_commit = fixture.make_v2()

        async def journey():
            update_id = None
            for reconnect in range(2):
                async with stdio_client(self.parameters(fixture.service.root)) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                        self.assertIn('prepare_source_update', list(tools))
                        prepare = tools['prepare_source_update']
                        self.assertFalse(prepare.annotations.readOnlyHint)
                        self.assertTrue(prepare.annotations.openWorldHint)
                        self.assertFalse(prepare.inputSchema['properties']['fetch_remote']['default'])
                        for name in ('get_source_update_status', 'get_source_update_items'):
                            self.assertTrue(tools[name].annotations.readOnlyHint)
                            self.assertFalse(tools[name].annotations.openWorldHint)
                        if reconnect == 0:
                            summary = await self.call(session, 'prepare_source_update', {
                                'job_id': fixture.job_id, 'v2_commit': v2_commit,
                                'local_repository': str(fixture.repo)})
                            self.assertEqual(summary['state'], 'prepared')
                            self.assertFalse(summary['network_attempted'])
                            self.assertFalse(summary['approved'])
                            self.assertFalse(summary['enabled'])
                            update_id = summary['update_id']
                        status = await self.call(session, 'get_source_update_status', {'update_id': update_id})
                        self.assertEqual(status['counts'], {'added': 1, 'modified': 1, 'deleted': 1, 'unchanged': 2})
                        items = []
                        for offset in (0, 2, 4):
                            page = await self.call(session, 'get_source_update_items', {
                                'update_id': update_id, 'offset': offset, 'limit': 2})
                            self.assertEqual(page['total'], 5)
                            self.assertLessEqual(len(page['items']), 2)
                            items.extend(page['items'])
                        self.assertEqual(len({item['id'] for item in items}), 5)
                        self.assertTrue(all(item['v2_review_status'] == ('unknown_not_present' if item['change'] == 'deleted' else 'unknown_requires_new_review') for item in items))
                        active = await self.call(session, 'inspect_skill', {'skill_id': 'fixture-0'})
                        self.assertIn('V1', active['body'])
                        self.assertNotIn('V2', active['body'])
                        rejected = await session.call_tool('get_source_update_items', {'update_id': update_id, 'limit': 101})
                        self.assertTrue(rejected.isError)

        asyncio.run(journey())
