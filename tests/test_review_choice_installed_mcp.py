"""Real installed-wheel stdio journey for new review choices, synthetic assets only.

Run with the installed-wheel Python. Servers use -I and strip PYTHONPATH, so
repository imports cannot silently replace the installed implementation. The
client confirmation is explicitly a synthetic host submission, not human proof.
"""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import unittest

from tests import test_review_choice_session as fixtures


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'optional MCP SDK not installed')
class ReviewChoiceInstalledMcpTests(unittest.TestCase):
    def test_new_choice_export_withdraw_across_installed_stdio_processes(self):
        from mcp import ClientSession, StdioServerParameters, types
        from mcp.client.stdio import stdio_client
        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        export = fixture.base / 'installed-export'
        received = []

        async def elicitation(context, params):
            display = json.loads(params.message.split('\n', 1)[1])
            received.append(display)
            self.assertEqual(display['manifest_digest'], fixture.key)
            self.assertEqual(display['source'], fixture.manifest['source'])
            self.assertIn(display['operation'], {'choose', 'export', 'withdraw'})
            if display['operation'] == 'choose':
                self.assertEqual(set(display['selected_ids']), set(fixture.ids))
                self.assertEqual(len(display['selected_review_remarks']), 4)
            if display['operation'] == 'export':
                self.assertEqual(display['destination'], str(export))
                self.assertEqual(display['selected_ids'], [fixture.ids[2]])
            return types.ElicitResult(action='accept', content={
                'confirm': True,
                'choice_binding': params.requestedSchema['properties']['choice_binding']['default']})

        async def call(session, tool, args):
            result = await session.call_tool(tool, args)
            wire = result.model_dump(by_alias=True)
            self.assertFalse(wire.get('isError'), str(result))
            value = wire.get('structuredContent')
            if value is not None:
                return value['result'] if set(value) == {'result'} else value
            for block in result.content:
                if getattr(block, 'text', None):
                    return json.loads(block.text)
            self.fail('Tool returned no JSON')

        async def confirm(session, **kwargs):
            preview = await call(session, 'preview_maintainer_release', {'release_digest': fixture.key, **kwargs})
            result = await call(session, 'confirm_maintainer_release', {'preview_id': preview['preview_id']})
            self.assertEqual(result['status'], 'choice_recorded', repr(result))
            self.assertFalse(result['human_identity_verified'])
            return result

        async def journey():
            env = {k: v for k, v in os.environ.items() if k not in {'PYTHONHOME', 'PYTHONPATH'}}
            parameters = StdioServerParameters(command=sys.executable, args=[
                '-I', '-m', 'ach', '--root', str(fixture.root), 'serve', '--transport', 'stdio',
                '--maintainer-release', str(fixture.path)], env=env)
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write, elicitation_callback=elicitation) as session:
                    await session.initialize()
                    releases = await call(session, 'list_maintainer_releases', {})
                    self.assertEqual(releases['releases'][0]['input_schema'], 'ach.review-choice/1')
                    first = await call(session, 'get_maintainer_release_items', {'release_digest': fixture.key, 'offset': 0, 'limit': 2})
                    second = await call(session, 'get_maintainer_release_items', {'release_digest': fixture.key, 'offset': first['next_offset'], 'limit': 2})
                    self.assertIsNone(second['next_offset'])
                    self.assertEqual({i['id'] for i in first['items'] + second['items']}, set(fixture.ids))
                    self.assertTrue(all(i['user_selectable'] for i in first['items'] + second['items']))
                    self.assertFalse((fixture.root / '.review-choice-library').exists())
                    self.assertFalse((fixture.root / '.maintainer-library').exists())
                    await confirm(session)
                    status = await call(session, 'resume_maintainer_release', {'job_id': fixture.key, 'local_repository': str(fixture.repo)})
                    self.assertEqual(status['status'], 'scheduled')
                    for _ in range(300):
                        progress = await call(session, 'get_maintainer_acquisition_progress', {'job_id': fixture.key})
                        if progress['acquisition_progress']['phase'] == 'complete' and 'background_worker' not in progress: break
                        await asyncio.sleep(0.02)
                    status = await call(session, 'get_maintainer_library_status', {'job_id': fixture.key})
                    self.assertEqual(status['package_configured'], 4)
                    self.assertEqual(status['guide_available'], 4)
                    self.assertFalse(status['execution_authorized'])
                    result = await confirm(session, operation='export', scope='selected', selected_ids=[fixture.ids[2]], destination=str(export))
                    self.assertTrue(result['outcome']['exported'])
                    self.assertFalse(result['outcome']['execution_authorized'])
                    self.assertEqual((export / fixture.ids[2] / 'binary.bin').read_bytes(), b'\0complete inert attachment')
                    self.assertTrue((export / fixture.ids[2] / 'never-run.py').is_file())
                    self.assertFalse((export / fixture.ids[0]).exists())
                    await confirm(session, operation='withdraw')
                    status = await call(session, 'get_maintainer_library_status', {'job_id': fixture.key, 'summary_only': False})
                    self.assertEqual(status['package_configured'], 0)
                    self.assertTrue(all(i['state'] == 'trust_not_active' for i in status['items']))
            # A distinct installed server must retain the withdrawal and managed bytes.
            async with stdio_client(parameters) as (read, write):
                async with ClientSession(read, write, elicitation_callback=elicitation) as session:
                    await session.initialize()
                    status = await call(session, 'get_maintainer_library_status', {'job_id': fixture.key, 'summary_only': False})
                    self.assertEqual(status['mode'], 'review_choice')
                    self.assertEqual(status['package_configured'], 0)
                    self.assertEqual(status['admitted'], 0)
                    self.assertTrue(all(i['state'] == 'trust_not_active' for i in status['items']))
                    self.assertTrue((export / fixture.ids[2] / 'binary.bin').exists())
                    self.assertFalse((fixture.root / '.maintainer-library').exists())
            self.assertEqual([d['operation'] for d in received], ['choose', 'export', 'withdraw'])
        asyncio.run(journey())


if __name__ == '__main__':
    unittest.main()
