"""Installed MCP resolver-to-read journeys with original, non-executing assets."""
import asyncio
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from ach.maintainer_results import digest
from ach.review_catalog import build_review_release
from tests import test_review_choice_session as fixtures
from tests import test_onboarding_mcp as onboarding
from tests.test_maintainer_library import commit


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'optional MCP SDK not installed')
class TaskContinuationMcpTests(unittest.TestCase):
    call = onboarding.OnboardingMcpTests.call
    parameters = onboarding.OnboardingMcpTests.parameters

    def test_task_compatibility_preserves_the_required_task_text_field(self):
        from ach.server.mcp_server import create_server
        from mcp.shared.memory import create_connected_server_and_client_session

        async def journey(root):
            async with create_connected_server_and_client_session(create_server(root)) as session:
                tool = next(t for t in (await session.list_tools()).tools if t.name == 'resolve_task')
                self.assertEqual(tool.inputSchema['required'], ['task_text'])
                self.assertNotIn('task', tool.inputSchema['properties'])
                result = await self.call(session, 'resolve_task', {'task': '整理会后记录'})
                self.assertEqual(result['task_text'], '整理会后记录')
                canonical = await self.call(session, 'resolve_task', {
                    'task_text': '整理会议纪要', 'task': '另一项任务',
                })
                self.assertEqual(canonical['task_text'], '整理会议纪要')
                for arguments in ({}, {'task': 17}, {'task': '   '},
                                  {'task_text': '', 'task': '另一项任务'}):
                    with self.subTest(arguments=arguments):
                        self.assertTrue((await session.call_tool('resolve_task', arguments)).isError)

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(journey(Path(temporary).resolve() / 'library'))

    def test_natural_language_plan_supplies_callable_versioned_read_steps(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.repo / 'skills/fixture-0/SKILL.md').write_text(
            '---\ndescription: Write weekly reports and action items，整理周报和行动项\n'
            'triggers: [weekly report, 周报]\ndependencies: [reference notes]\nversion: 2.3\n---\n'
            'Use supplied notes to produce a concise report.\n')
        (fixture.repo / 'experts/fixture-1/PLAYBOOK.md').write_text(
            '---\ndescription: Extract decisions from meeting minutes，提取会议纪要中的决策\n'
            'triggers: [meeting minutes, 会议纪要]\n---\nPreserve evidence and mark unknown owners.\n')
        fixed = commit(fixture.repo)
        fixture.catalog['source']['commit'] = fixed
        for item in fixture.catalog['items']:
            item['review_version'] = fixed
        fixture.manifest = build_review_release(fixture.catalog, release_id='continuation',
            publisher='Fixture', statement='Choose after reading.')
        fixture.key = digest(fixture.manifest)
        fixture.path.write_text(json.dumps(fixture.manifest))
        fixture.configured()
        async def journey():
            async with stdio_client(self.parameters(fixture.root)) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    for task, expected in [('Prepare weekly reports and action items', 'fixture-0'),
                                           ('请提取会议纪要中的决策', 'fixture-1')]:
                        plan = await self.call(session, 'resolve_task', {'task_text': task, 'agent': 'mcp-fixture-host'})
                        self.assertIn(expected, [v['id'] for v in plan['selected']])
                        self.assertFalse(plan['task_complete'])
                        self.assertEqual(plan['continuation']['state'], 'read_guidance')
                        self.assertNotIn('summary', plan)
                        selected = next(v for v in plan['selected'] if v['id'] == expected)
                        self.assertTrue(selected['reasons'])
                        self.assertFalse(selected['execution_authorized'])
                        self.assertEqual(selected['dependency_readiness'], 'unverified')
                        self.assertEqual(selected['source_commit'], fixed)
                        step = selected['next_call']
                        value = await self.call(session, step['tool'], step['arguments'])
                        self.assertEqual(value['version'], selected['version'])
                        self.assertEqual(value['manifest_digest'], selected['manifest_digest'])
                        self.assertEqual(set(selected['read_binding']), {'id', 'type', 'version', 'manifest_digest'})
                        for field, expected_value in selected['read_binding'].items():
                            self.assertEqual(value[field], expected_value)
                        self.assertTrue(value['body'])
                    empty = await self.call(session, 'resolve_task', {'task_text': '计算压缩空气储库的疲劳寿命'})
                    self.assertEqual(empty['selected'], [])
                    self.assertEqual(empty['continuation']['state'], 'no_match')
                    self.assertFalse(empty['task_complete'])
        asyncio.run(journey())

    async def check_binding(self, root, task, expected_fields):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        async with stdio_client(self.parameters(root)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                plan = await self.call(session, 'resolve_task', {'task_text': task})
                self.assertTrue(plan['selected'])
                chosen = plan['selected'][0]
                self.assertEqual(set(chosen['read_binding']), expected_fields)
                step = chosen['next_call']
                value = await self.call(session, step['tool'], step['arguments'])
                for field, expected in chosen['read_binding'].items():
                    self.assertEqual(value[field], expected)

    def test_formal_library_binding_uses_existing_read_fields(self):
        from tests.test_planning import write_formal_skill
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            write_formal_skill(root)
            asyncio.run(self.check_binding(root, 'Generate HTML landing page', {'id', 'type', 'version'}))

    def test_legacy_maintainer_binding_uses_release_identity(self):
        from tests import test_maintainer_library as legacy
        fixture = legacy.MaintainerLibraryTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.admitted()
        asyncio.run(self.check_binding(fixture.root, 'sample-00', {'id', 'type', 'release_id', 'manifest_digest'}))
