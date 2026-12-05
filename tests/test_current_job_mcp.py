"""Current first-run job lookup over the public MCP interface."""
import asyncio
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'optional MCP SDK not installed')
class CurrentJobMcpTests(unittest.TestCase):
    def test_selected_first_run_progress_does_not_require_the_job_id(self):
        from ach.release_session import ReleaseSession
        from ach.server.mcp_server import create_server
        from mcp.shared.memory import create_connected_server_and_client_session

        async def journey(root):
            choice = ReleaseSession(root).operator_first_run('all', confirm=True)
            job_id = choice['first_run']['job_id']
            async with create_connected_server_and_client_session(create_server(root)) as session:
                explicit = await session.call_tool('get_maintainer_acquisition_progress', {'job_id': job_id})
                self.assertFalse(explicit.isError, str(explicit))
                implicit = await session.call_tool('get_maintainer_acquisition_progress', {})
                self.assertFalse(implicit.isError, str(implicit))
                self.assertEqual(implicit.structuredContent['job_id'], job_id)
                self.assertEqual(implicit.structuredContent['acquisition_counts'],
                                 explicit.structuredContent['acquisition_counts'])
                self.assertEqual(implicit.structuredContent['acquisition_progress']['phase'], 'not_started')
            self.assertFalse((root / '.review-choice-library/sources').exists())

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(journey(Path(directory).resolve() / 'library'))

    def test_selected_first_run_summary_does_not_require_the_job_id(self):
        from ach.release_session import ReleaseSession
        from ach.server.mcp_server import create_server
        from mcp.shared.memory import create_connected_server_and_client_session

        async def journey(root):
            job_id = ReleaseSession(root).operator_first_run('all', confirm=True)['first_run']['job_id']
            async with create_connected_server_and_client_session(create_server(root)) as session:
                summary = await session.call_tool('get_maintainer_library_status', {})
                self.assertFalse(summary.isError, str(summary))
                self.assertEqual(summary.structuredContent['job_id'], job_id)
                self.assertEqual(summary.structuredContent['selected_total'], 724)
                self.assertNotIn('items', summary.structuredContent)
                first = await session.call_tool('get_maintainer_library_status', {'summary_only': False, 'limit': 2})
                self.assertFalse(first.isError, str(first))
                self.assertEqual(len(first.structuredContent['items']), 2)
                second = await session.call_tool('get_maintainer_library_status', {
                    'summary_only': False, 'offset': 2, 'limit': 2,
                    'expected_revision': first.structuredContent['items_revision']})
                self.assertFalse(second.isError, str(second))
                self.assertEqual(second.structuredContent['job_id'], job_id)
                self.assertFalse({i['id'] for i in first.structuredContent['items']}
                                 & {i['id'] for i in second.structuredContent['items']})
            self.assertFalse((root / '.review-choice-library/sources').exists())

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(journey(Path(directory).resolve() / 'library'))

    def test_missing_job_id_requires_a_selected_first_run(self):
        from ach.release_session import ReleaseSession
        from ach.server.mcp_server import create_server
        from mcp.shared.memory import create_connected_server_and_client_session
        from tests.test_review_catalog import minimal_review_release

        async def reject_missing(root, **options):
            async with create_connected_server_and_client_session(create_server(root, **options)) as session:
                for name in ('get_maintainer_acquisition_progress', 'get_maintainer_library_status'):
                    result = await session.call_tool(name, {})
                    self.assertTrue(result.isError, str(result))
                    self.assertIn('specify job_id explicitly', result.content[0].text)

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory).resolve()
            asyncio.run(reject_missing(base / 'undecided'))
            skipped = base / 'skipped'
            ReleaseSession(skipped).operator_first_run('skip', confirm=True)
            asyncio.run(reject_missing(skipped))
            selected = base / 'custom'
            ReleaseSession(selected).operator_first_run('all', confirm=True)
            custom = base / 'custom.json'
            custom.write_text(json.dumps(minimal_review_release()))
            asyncio.run(reject_missing(selected, maintainer_release_paths=[custom]))

    def test_explicit_empty_job_id_is_not_replaced_by_the_first_run_job(self):
        from ach.release_session import ReleaseSession
        from ach.server.mcp_server import create_server
        from mcp.shared.memory import create_connected_server_and_client_session

        async def journey(root):
            ReleaseSession(root).operator_first_run('all', confirm=True)
            async with create_connected_server_and_client_session(create_server(root)) as session:
                for name in ('get_maintainer_acquisition_progress', 'get_maintainer_library_status'):
                    result = await session.call_tool(name, {'job_id': ''})
                    self.assertTrue(result.isError, str(result))

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(journey(Path(directory).resolve() / 'library'))

    def test_explicit_other_job_remains_distinct_and_start_still_requires_id(self):
        from ach.maintainer_library import HostDecision
        from ach.maintainer_results import digest
        from ach.release_session import ReleaseSession
        from ach.review_choice_library import ReviewChoiceLibrary
        from ach.server.mcp_server import create_server
        from mcp.shared.memory import create_connected_server_and_client_session
        from tests.test_review_catalog import minimal_review_release

        async def journey(root):
            first_id = ReleaseSession(root).operator_first_run('all', confirm=True)['first_run']['job_id']
            other = minimal_review_release()
            other_id = digest(other)
            library = ReviewChoiceLibrary(root, consent_handler=lambda _: HostDecision(True, 'test-choice'))
            library.choose(other, expected_digest=other_id, selected_ids=[item['id'] for item in other['results']])
            async with create_connected_server_and_client_session(create_server(root)) as session:
                default = await session.call_tool('get_maintainer_acquisition_progress', {})
                explicit = await session.call_tool('get_maintainer_acquisition_progress', {'job_id': other_id})
                self.assertFalse(default.isError, str(default))
                self.assertFalse(explicit.isError, str(explicit))
                self.assertEqual(default.structuredContent['job_id'], first_id)
                self.assertEqual(explicit.structuredContent['job_id'], other_id)
                start = await session.call_tool('start_maintainer_acquisition', {'fetch_remote': True})
                self.assertTrue(start.isError, str(start))
            self.assertFalse((root / '.review-choice-library/sources').exists())

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(journey(Path(directory).resolve() / 'library'))
