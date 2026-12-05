"""Public installed MCP resource reads, including byte boundaries and provenance."""
import asyncio
import base64
import importlib.util
import json
import unittest

from ach.maintainer_results import digest
from ach.review_catalog import build_review_release
from tests import test_review_choice_session as fixtures
from tests import test_onboarding_mcp as onboarding
from tests.test_maintainer_library import commit


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'optional MCP SDK not installed')
class CapabilityResourceMcpTests(unittest.TestCase):
    call = onboarding.OnboardingMcpTests.call
    parameters = onboarding.OnboardingMcpTests.parameters

    def test_guidance_and_references_are_paged_bound_and_identical_after_restart(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        body = '---\ndescription: Prepare weekly reports\n---\n' + '中文正文，先读 references/notes.md。\n' * 30
        folder = fixture.repo / 'skills/fixture-0'
        (folder / 'SKILL.md').write_text(body)
        (folder / 'references').mkdir()
        (folder / 'references/notes.md').write_text('Reference: keep original facts.\n')
        (folder / 'malformed.bin').write_bytes(b'hello\xe4')
        (folder / 'never-run.py').chmod(0o755)
        fixed = commit(fixture.repo)
        fixture.catalog['source']['commit'] = fixed
        for item in fixture.catalog['items']:
            item['review_version'] = fixed
        fixture.manifest = build_review_release(fixture.catalog, release_id='resources', publisher='Fixture', statement='Read then choose.')
        fixture.key = digest(fixture.manifest)
        fixture.path.write_text(json.dumps(fixture.manifest))
        fixture.configured()
        async def journey():
            args = None
            for restart in range(2):
                async with stdio_client(self.parameters(fixture.root)) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        if args is None:
                            plan = await self.call(session, 'resolve_task', {'task_text': 'Prepare weekly reports'})
                            selected = next(v for v in plan['selected'] if v['id'] == 'fixture-0')
                            args = {'capability_id': selected['id'], 'capability_type': selected['type'], 'read_binding': selected['read_binding']}
                        page = await self.call(session, 'read_capability_resource', {**args, 'limit': 257})
                        self.assertFalse(page['body_complete'])
                        self.assertEqual(page['path'], 'SKILL.md')
                        content = page['body']
                        while page['next_offset'] is not None:
                            self.assertGreater(page['next_offset'], page['offset'])
                            page = await self.call(session, 'read_capability_resource', {**args, 'offset': page['next_offset'], 'limit': 257})
                            content += page['body']
                        self.assertEqual(content, body)
                        self.assertTrue(page['end_of_resource'])
                        self.assertFalse(page['body_complete'])
                        reference = await self.call(session, 'read_capability_resource', {**args, 'path': 'references/notes.md'})
                        self.assertEqual(reference['body'], 'Reference: keep original facts.\n')
                        self.assertFalse(reference['execution_authorized'])
                        binary = await self.call(session, 'read_capability_resource', {**args, 'path': 'binary.bin', 'encoding': 'base64'})
                        self.assertEqual(base64.b64decode(binary['data_base64']), b'\0complete inert attachment')
                        self.assertFalse(binary['execution_authorized'])
                        script = await self.call(session, 'read_capability_resource', {**args, 'path': 'never-run.py'})
                        self.assertTrue(script['executable_bit'])
                        self.assertFalse(script['execution_authorized'])
                        rejected_binary = await session.call_tool('read_capability_resource', {**args, 'path': 'binary.bin'})
                        self.assertTrue(rejected_binary.isError)
                        malformed = await session.call_tool('read_capability_resource', {**args, 'path': 'malformed.bin'})
                        self.assertTrue(malformed.isError)
                        malformed_binary = await self.call(session, 'read_capability_resource', {**args, 'path': 'malformed.bin', 'encoding': 'base64'})
                        self.assertEqual(base64.b64decode(malformed_binary['data_base64']), b'hello\xe4')


                        for changes in ({'path': '../SKILL.md'}, {'path': '/etc/passwd'},
                                        {'read_binding': {**args['read_binding'], 'manifest_digest': '0' * 64}}):
                            rejected = await session.call_tool('read_capability_resource', {**args, **changes})
                            self.assertTrue(rejected.isError)
                        if restart == 1:
                            retained = fixture.root / '.review-choice-library/entries/skills/fixture-0/complete/references/notes.md'
                            outside = fixture.base / 'outside.txt'
                            outside.write_text('Must stay outside the resource boundary')
                            retained.unlink()
                            retained.symlink_to(outside)
                            rejected = await session.call_tool('read_capability_resource', {**args, 'path': 'references/notes.md'})
                            self.assertTrue(rejected.isError)
                            self.assertEqual(outside.read_text(), 'Must stay outside the resource boundary')

        asyncio.run(journey())
