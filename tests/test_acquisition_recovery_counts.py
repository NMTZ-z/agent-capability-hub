"""Public MCP coverage for a partially resumed source acquisition."""
import asyncio
from contextlib import nullcontext
import copy
import importlib.util
import json
import socket
import unittest
from unittest.mock import patch

from ach.maintainer_results import digest
from ach.remote_git_source import RemoteFetchError, SharedRemoteSnapshot
from ach.review_catalog import build_review_release
from ach.release_session import ReleaseSession
from ach.review_choice_library import ReviewChoiceLibrary
from tests import test_review_choice_session


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'optional MCP SDK not installed')
class AcquisitionRecoveryCountsTests(unittest.TestCase):
    def test_partial_recovery_reclassifies_only_unprocessed_source_items(self):
        from mcp.shared.memory import create_connected_server_and_client_session
        from ach.server import mcp_server

        async def wait_until(session, predicate):
            for _ in range(300):
                result = await session.call_tool('get_maintainer_acquisition_progress', {'job_id': fixture.key})
                self.assertFalse(result.isError, str(result))
                value = result.structuredContent
                if predicate(value):
                    return value
                await asyncio.sleep(0.02)
            self.fail('acquisition did not reach the expected state')

        async def journey(server, prime_cache, package_fails):
            async with create_connected_server_and_client_session(server) as session:
                first = await session.call_tool('start_maintainer_acquisition', {'job_id': fixture.key, 'fetch_remote': True})
                self.assertEqual(first.structuredContent['status'], 'scheduled')
                failed = await wait_until(session, lambda v: v['acquisition_progress']['phase'] == 'waiting_for_retry'
                                          and 'recovery_token' in v)
                attempt = first.structuredContent.get('attempt_id', '')
                self.assertRegex(attempt, r'^[0-9a-f]{32}$')
                self.assertEqual(attempt, failed['acquisition_progress']['attempt_id'])
                self.assertEqual(failed['acquisition_counts']['failed'], 4)
                manager = SharedRemoteSnapshot(fixture.root / '.review-choice-library/sources',
                                               fixture.manifest['source'], transport=copy_local)
                if prime_cache:
                    manager.acquire(allow_fetch=True)
                start = await session.call_tool('start_maintainer_acquisition', {
                    'job_id': fixture.key, 'after_attempt': failed['recovery_token'],
                    'fetch_remote': not prime_cache, 'max_items': 1})
                self.assertEqual(start.structuredContent['status'], 'scheduled')
                partial = await wait_until(session, lambda v: v['acquisition_progress']['phase'] == 'paused'
                                           and v['acquisition_progress']['background_active'] is False)
                resumed_attempt = start.structuredContent.get('attempt_id', '')
                self.assertRegex(resumed_attempt, r'^[0-9a-f]{32}$')
                self.assertNotEqual(resumed_attempt, attempt)
                self.assertEqual(resumed_attempt, partial['acquisition_progress']['attempt_id'])
                self.assertEqual(partial['acquisition_progress']['source_status'],
                                 'cached' if prime_cache else 'fetched')
                expected = {'success': 0 if package_fails else 1, 'pending_retry': 3,
                            'restricted': 0, 'failed': 1 if package_fails else 0}
                self.assertEqual(partial['acquisition_counts'], expected)
                summary = await session.call_tool('get_maintainer_library_status', {'job_id': fixture.key})
                self.assertFalse(summary.isError, str(summary))
                self.assertEqual(summary.structuredContent['acquisition_counts'], expected)
                prior_receipt = summary.structuredContent['last_acquisition']
                acquisition_path = fixture.root / '.review-choice-library/runs' / fixture.key / 'acquisition.json'
                prior_receipt_bytes = acquisition_path.read_bytes()
                page = await session.call_tool('get_maintainer_library_status', {
                    'job_id': fixture.key, 'summary_only': False, 'state': 'pending_source', 'limit': 4})
                self.assertFalse(page.isError, str(page))
                self.assertEqual(page.structuredContent['items_total'], 3)
                for item in page.structuredContent['items']:
                    self.assertEqual(item['acquisition_outcome'], 'pending_retry')
                    self.assertNotIn('reason', item)
                    self.assertFalse(item['execution_authorized'])
                receipt_path = manager.cache / 'ach-snapshot.json'
                receipt = json.loads(receipt_path.read_text())
                receipt['root_tree'] = '0' * 40
                receipt_path.write_text(json.dumps(receipt))
                damaged = await session.call_tool('get_maintainer_library_status', {'job_id': fixture.key})
                self.assertFalse(damaged.isError, str(damaged))
                self.assertEqual(damaged.structuredContent['acquisition_counts'],
                                 {'success': 0, 'pending_retry': 0, 'restricted': 0, 'failed': 4})
                self.assertEqual(damaged.structuredContent['acquisition_progress']['source_status'], 'cache_invalid')
                self.assertEqual(damaged.structuredContent['last_acquisition'], prior_receipt)
                self.assertEqual(acquisition_path.read_bytes(), prior_receipt_bytes)
                page = await session.call_tool('get_maintainer_library_status', {
                    'job_id': fixture.key, 'summary_only': False, 'state': 'pending_source', 'limit': 4})
                self.assertFalse(page.isError, str(page))
                self.assertEqual(page.structuredContent['items_total'], 3)
                for item in page.structuredContent['items']:
                    self.assertEqual(item['acquisition_outcome'], 'failed')
                    self.assertEqual(item['reason'], '来源快照校验失败，原文件已保留。')
                    self.assertFalse(item['execution_authorized'])
                progress = await session.call_tool('get_maintainer_acquisition_progress', {'job_id': fixture.key})
                self.assertFalse(progress.isError, str(progress))
                self.assertFalse(progress.structuredContent['filesystem_verified'])
                self.assertEqual(progress.structuredContent['acquisition_counts'], expected)
                private_path = '/private/example-owner/source-cache'
                with patch.object(SharedRemoteSnapshot, 'acquire', side_effect=PermissionError(private_path)):
                    denied = await session.call_tool('get_maintainer_library_status', {
                        'job_id': fixture.key, 'summary_only': False, 'limit': 4})
                self.assertFalse(denied.isError, str(denied))
                self.assertEqual(denied.structuredContent['acquisition_progress']['source_status'],
                                 'source_integrity_failure')
                self.assertNotIn(private_path, json.dumps(denied.structuredContent, ensure_ascii=False))
                self.assertEqual(denied.structuredContent['last_acquisition'], prior_receipt)
                self.assertEqual(acquisition_path.read_bytes(), prior_receipt_bytes)
                self.assertEqual(len(failures), 1)

        for prime_cache, package_fails in ((True, False), (False, False), (False, True)):
            with self.subTest(source='cached' if prime_cache else 'fetched', package_fails=package_fails):
                fixture = test_review_choice_session.ReviewChoiceSessionTests()
                fixture.setUp()
                self.addCleanup(fixture.doCleanups)
                catalog = copy.deepcopy(fixture.catalog)
                catalog['source']['repository'] = 'https://github.com/ach-synthetic-fixture/recovery'
                fixture.manifest = build_review_release(catalog, release_id='partial-recovery',
                                                        publisher='Fixture', statement='Synthetic selection')
                fixture.key = digest(fixture.manifest)
                fixture.path.write_text(json.dumps(fixture.manifest))
                fixture.session = ReleaseSession(fixture.root, [fixture.path])
                fixture.confirm(fixture.preview())
                failures = []

                def copy_local(source, snapshot):
                    return snapshot.acquire(fixture.repo)

                def transport(source, snapshot):
                    if not failures:
                        failures.append(True)
                        raise RemoteFetchError('transport_failed', 'synthetic source failure')
                    return copy_local(source, snapshot)

                def library(*args, **kwargs):
                    return ReviewChoiceLibrary(*args, source_transport=transport, **kwargs)

                download = (patch.object(ReviewChoiceLibrary, '_download', side_effect=OSError('synthetic package failure'))
                            if package_fails else nullcontext())
                with patch.object(socket.socket, 'connect', side_effect=AssertionError('external network forbidden')), \
                     patch.object(socket.socket, 'connect_ex', side_effect=AssertionError('external network forbidden')), \
                     patch.object(mcp_server, 'ReviewChoiceLibrary', side_effect=library), download:
                    server = mcp_server.create_server(fixture.root, maintainer_release_paths=[fixture.path])
                    asyncio.run(journey(server, prime_cache, package_fails))
