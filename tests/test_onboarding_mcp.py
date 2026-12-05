"""Installed MCP first-use journeys; no upstream downloads or source execution."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest



@unittest.skipUnless(importlib.util.find_spec('mcp'), 'optional MCP SDK not installed')
class OnboardingMcpTests(unittest.TestCase):
    async def call(self, session, name, arguments=None):
        result = await session.call_tool(name, arguments or {})
        self.assertFalse(result.isError, str(result))
        value = result.structuredContent
        if value is not None:
            return value['result'] if set(value) == {'result'} else value
        return json.loads(next(block.text for block in result.content if hasattr(block, 'text')))

    def parameters(self, root, *, acquisition_fixture=False):
        from mcp import StdioServerParameters
        entry = ['-I', '-m', 'ach']
        if acquisition_fixture:
            entry = ['-I', '-c', '''
import json
from ach.cli import main
from ach.review_choice_library import ReviewChoiceLibrary

def record_resume(self, job_id, *, fetch_remote=False, **kwargs):
    (self.root / "test-acquisition.json").write_text(
        json.dumps({"job_id": job_id, "fetch_remote": fetch_remote}))

ReviewChoiceLibrary.resume = record_resume
raise SystemExit(main())
''']
        return StdioServerParameters(command=sys.executable,
            args=[*entry, '--root', str(root), 'serve', '--transport', 'stdio'],
            env={k: v for k, v in os.environ.items() if k not in {'PYTHONHOME', 'PYTHONPATH'}})

    def test_new_install_discovers_bounded_catalog_without_release_configuration(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        async def journey(root):
            async with stdio_client(self.parameters(root)) as (read, write):
                async with ClientSession(read, write) as session:
                    initialized = await session.initialize()
                    self.assertIn('get_first_run_status', initialized.instructions or '')
                    tools = {tool.name: tool for tool in (await session.list_tools()).tools}
                    for name in ('start_maintainer_acquisition', 'resume_maintainer_release'):
                        self.assertTrue(tools[name].annotations.openWorldHint)
                    status = await self.call(session, 'get_first_run_status')
                    self.assertEqual(status['decision'], 'undecided')
                    self.assertTrue(status['introduction_required'])
                    self.assertEqual(status['choices'], ['all', 'skip'])
                    self.assertEqual(status['summary']['total_assets'], 724)
                    self.assertEqual(status['summary']['types'], {'expert': 429, 'skill': 295})
                    self.assertEqual(status['summary']['first_setup_groups'], {
                        'no_explicit_issue_including_use_notes': 109,
                        'with_specific_remarks': 614, 'uncertain_included_content': 1})
                    self.assertFalse(status['summary']['runtime_certified'])
                    self.assertEqual(status['summary']['source']['commit'],
                                     '4d5544f81d2d5d37a3e6c2ab579544fc281e6c75')
                    self.assertLess(len(json.dumps(status, ensure_ascii=False)), 12000)
                    page = await self.call(session, 'get_maintainer_release_items', {
                        'release_digest': status['release_digest'], 'limit': 2})
                    self.assertEqual(page['total'], 724)
                    self.assertEqual(len(page['items']), 2)
                    self.assertTrue(all(item['remark'] for item in page['items']))
                    self.assertEqual(page['next_offset'], 2)
                    self.assertFalse((root / '.review-choice-library').exists())
                    self.assertFalse((root / '.maintainer-library').exists())
        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(journey(Path(temporary).resolve() / 'new-root'))

    def test_skip_is_shared_after_restart_without_another_prompt(self):
        from mcp import ClientSession, types
        from mcp.client.stdio import stdio_client
        prompts = []
        async def confirm(context, params):
            prompts.append(params.message)
            field = params.requestedSchema['properties']['confirm']
            options = {option['title']: option['const'] for option in field['oneOf']}
            self.assertEqual(list(options), ['稍后再选', '全部启用', '跳过'])
            self.assertEqual(field['default'], options['稍后再选'])
            return types.ElicitResult(action='accept', content={'confirm': options['跳过']})
        async def journey(root):
            async with stdio_client(self.parameters(root)) as (read, write):
                async with ClientSession(read, write, elicitation_callback=confirm) as session:
                    await session.initialize()
                    preview = await self.call(session, 'preview_first_run')
                    result = await self.call(session, 'confirm_maintainer_release', {'preview_id': preview['preview_id']})
                    self.assertEqual(result['status'], 'choice_recorded')
                    self.assertEqual(result['first_run']['decision'], 'skip')
                    repeated = await self.call(session, 'preview_first_run', {'choice': 'all'})
                    self.assertEqual(repeated['status'], 'already_decided')
            async with stdio_client(self.parameters(root)) as (read, write):
                async with ClientSession(read, write, elicitation_callback=confirm) as session:
                    await session.initialize()
                    status = await self.call(session, 'get_first_run_status')
                    self.assertEqual(status['decision'], 'skip')
                    self.assertFalse(status['introduction_required'])
                    self.assertNotIn('summary', status)
                    search = await self.call(session, 'search_capabilities', {'query': 'writing'})
                    self.assertEqual(search['items'], [])
                    self.assertTrue(search['hint'])
                    self.assertEqual((await self.call(session, 'list_maintainer_releases'))['releases'][0]['total'], 724)
            self.assertEqual(len(prompts), 1)
            self.assertFalse((root / '.review-choice-library').exists())
        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(journey(Path(temporary).resolve() / 'new-root'))

    def test_all_schedules_fixed_source_for_full_target_once_over_stdio(self):
        from mcp import ClientSession, types
        from mcp.client.stdio import stdio_client
        prompts = []
        async def confirm(context, params):
            prompts.append(params.message)
            field = params.requestedSchema['properties']['confirm']
            options = {option['title']: option['const'] for option in field['oneOf']}
            self.assertEqual(list(options), ['稍后再选', '全部启用', '跳过'])
            self.assertEqual(field['default'], options['稍后再选'])
            return types.ElicitResult(action='accept', content={'confirm': options['全部启用']})
        async def journey(root):
            async with stdio_client(self.parameters(root, acquisition_fixture=True)) as (read, write):
                async with ClientSession(read, write, elicitation_callback=confirm) as session:
                    await session.initialize()
                    preview = await self.call(session, 'preview_first_run')
                    result = await self.call(session, 'confirm_maintainer_release', {'preview_id': preview['preview_id']})
                    self.assertEqual(result['first_run']['decision'], 'all')
                    self.assertLess(len(json.dumps(result)), 5000)
                    self.assertFalse(result['execution_authorized'])
                    self.assertEqual(result['acquisition']['status'], 'scheduled')
                    self.assertTrue(result['acquisition']['attempt_id'])
                    receipt = root / 'test-acquisition.json'
                    for _ in range(100):
                        if receipt.exists():
                            break
                        await asyncio.sleep(0.02)
                    self.assertEqual(json.loads(receipt.read_bytes()), {
                        'job_id': result['first_run']['job_id'], 'fetch_remote': True})
            async with stdio_client(self.parameters(root, acquisition_fixture=True)) as (read, write):
                async with ClientSession(read, write, elicitation_callback=confirm) as session:
                    await session.initialize()
                    state = await self.call(session, 'get_first_run_status')
                    self.assertEqual(state['decision'], 'all')
                    self.assertNotIn('summary', state)
                    job = await self.call(session, 'get_maintainer_library_status', {'job_id': state['job_id']})
                    self.assertEqual(job['selected_total'], 724)
                    self.assertEqual(job['package_configured'], 0)
                    self.assertEqual(job['items_total'], 724)
                    self.assertNotIn('items', job)
                    self.assertLess(len(json.dumps(job)), 12000)
                    page = await self.call(session, 'get_maintainer_library_status', {
                        'job_id': state['job_id'], 'summary_only': False, 'limit': 100})
                    self.assertEqual(len(page['items']), 100)
                    self.assertEqual(page['next_offset'], 100)
                    self.assertLess(len(json.dumps(page)), 35000)
            self.assertEqual(len(prompts), 1)
            self.assertFalse((root / '.review-choice-library/sources').exists())
        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(journey(Path(temporary).resolve() / 'new-root'))

    def test_functional_catalog_is_explicit_paged_and_unknown_before_acquisition(self):
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client
        async def journey(root):
            async with stdio_client(self.parameters(root)) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    status = await self.call(session, 'get_first_run_status')
                    offset, identities = 0, set()
                    while offset is not None:
                        page = await self.call(session, 'get_functional_catalog', {
                            'release_digest': status['release_digest'], 'offset': offset, 'limit': 100})
                        self.assertEqual(page['total'], 724)
                        self.assertFalse(page['downloads_started'])
                        self.assertFalse(page['returns_bodies'])
                        for card in page['items']:
                            identity = (card['type'], card['id'])
                            self.assertNotIn(identity, identities)
                            identities.add(identity)
                            self.assertEqual(card['source_metadata']['purpose_status'], 'unknown')
                            self.assertEqual(card['catalog_status'], 'not_acquired')
                            self.assertNotIn('body', card)
                            self.assertNotIn('remark', card)
                        offset = page['next_offset']
                    self.assertEqual(len(identities), 724)
                    rejected = await session.call_tool('get_functional_catalog', {
                        'release_digest': status['release_digest'], 'limit': 101})
                    self.assertTrue(rejected.isError)
                    self.assertFalse((root / '.review-choice-library').exists())
        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(journey(Path(temporary).resolve() / 'catalog-root'))

    def test_full_library_confirmation_is_bounded_over_real_stdio(self):
        from mcp import ClientSession, types
        from mcp.client.stdio import stdio_client
        prompts = []

        async def decline(context, params):
            prompts.append(params.message)
            self.assertLessEqual(len(params.message.encode()), 16384)
            display = json.loads(params.message.split('\n', 1)[1])
            self.assertEqual(display['selection_scope'], 'all')
            self.assertEqual(display['selected_count'], 724)
            self.assertIn('review_summary', display)
            return types.ElicitResult(action='decline')

        async def journey(root):
            async with stdio_client(self.parameters(root)) as (read, write):
                async with ClientSession(read, write, elicitation_callback=decline) as session:
                    await session.initialize()
                    status = await self.call(session, 'get_first_run_status')
                    preview = await self.call(session, 'preview_maintainer_release', {
                        'release_digest': status['release_digest'], 'scope': 'all'})
                    result = await self.call(session, 'confirm_maintainer_release', {
                        'preview_id': preview['preview_id']})
                    self.assertEqual(result['status'], 'confirmation_decline')
                    self.assertFalse(result['changed'])
                    after = await self.call(session, 'get_first_run_status')
                    self.assertEqual(after['decision'], 'undecided')
            self.assertEqual(len(prompts), 1)

        with tempfile.TemporaryDirectory() as temporary:
            asyncio.run(journey(Path(temporary).resolve() / 'full-library-prompt'))
