"""Real MCP scheduling with a synthetic transport barrier; no external network."""
import asyncio
from datetime import timedelta
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

from ach.maintainer_results import digest
from ach.review_catalog import build_review_release
from tests import test_review_choice_session as fixtures
from tests import test_onboarding_mcp as onboarding


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'optional MCP SDK not installed')
class AcquisitionProgressMcpTests(unittest.TestCase):
    call = onboarding.OnboardingMcpTests.call

    def test_verified_status_is_bounded_and_pages_detect_changes(self):
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.confirm(fixture.preview())
        with patch.dict(sys.modules, dict(zip(('mcp', 'mcp.server', 'mcp.server.fastmcp'), fake_mcp_modules()))):
            server = create_server(fixture.root, maintainer_release_paths=[fixture.path])

        async def journey():
            resumed = await server.tools['resume_maintainer_release'](fixture.key, local_repository=str(fixture.repo))
            self.assertEqual(resumed['status'], 'scheduled')
            for _ in range(300):
                progress = await server.tools['get_maintainer_acquisition_progress'](fixture.key)
                if progress['acquisition_progress']['phase'] == 'complete' and 'background_worker' not in progress: break
                await asyncio.sleep(0.02)
            summary = await server.tools['get_maintainer_library_status'](fixture.key)
            self.assertNotIn('items', summary)
            self.assertEqual(summary['items_total'], 4)
            first = await server.tools['get_maintainer_library_status'](fixture.key, summary_only=False, limit=2)
            self.assertEqual(len(first['items']), 2)
            self.assertEqual(first['next_offset'], 2)
            self.assertTrue(all(not item['execution_authorized'] for item in first['items']))
            second = await server.tools['get_maintainer_library_status'](
                fixture.key, summary_only=False, offset=2, limit=2, expected_revision=first['items_revision'])
            self.assertEqual(len({item['id'] for item in first['items'] + second['items']}), 4)
            self.assertIsNone(second['next_offset'])
            with self.assertRaisesRegex(ValueError, 'revision'):
                await server.tools['get_maintainer_library_status'](fixture.key, summary_only=False, offset=2, limit=2)
            item = fixture.root / '.review-choice-library' / 'entries' / fixture.ids[0] / 'complete' / 'binary.bin'
            item.write_bytes(b'tampered')
            changed = await server.tools['get_maintainer_library_status'](fixture.key)
            self.assertEqual(changed['acquisition_counts']['failed'], 1)
            restart = await server.tools['start_maintainer_acquisition'](fixture.key, local_repository=str(fixture.repo))
            self.assertEqual(restart['status'], 'inspection_required')
            self.assertEqual(restart['next_tool'], 'get_maintainer_library_status')
            with self.assertRaisesRegex(ValueError, 'changed'):
                await server.tools['get_maintainer_library_status'](
                    fixture.key, summary_only=False, offset=2, limit=2, expected_revision=first['items_revision'])
            failures = await server.tools['get_maintainer_library_status'](
                fixture.key, summary_only=False, state='binding_mismatch')
            self.assertEqual(failures['items_total'], 1)
            self.assertEqual(failures['items'][0]['id'], fixture.ids[0])
            ctx = type('Context', (), {'session': fixture.host})()
            preview = server.tools['preview_maintainer_release'](fixture.key, operation='withdraw', ctx=ctx)
            withdrawn = await server.tools['confirm_maintainer_release'](preview['preview_id'], ctx=ctx)
            self.assertNotIn('items', withdrawn['outcome']['status'])
            self.assertEqual(withdrawn['outcome']['status']['items_total'], 4)
            progress = await server.tools['get_maintainer_acquisition_progress'](fixture.key)
            self.assertEqual(progress['acquisition_counts']['success'], 0)
            self.assertEqual(progress['acquisition_progress']['phase'], 'selection_inactive')
            self.assertNotIn('recovery_token', progress)
            self.assertEqual(withdrawn['outcome']['status']['acquisition_progress']['phase'], 'selection_inactive')
        asyncio.run(journey())

    def test_temporary_item_failure_stays_recoverable_after_batch_finishes(self):
        from ach.review_choice_library import ReviewChoiceLibrary
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.confirm(fixture.preview())
        with patch.dict(sys.modules, dict(zip(('mcp', 'mcp.server', 'mcp.server.fastmcp'), fake_mcp_modules()))):
            server = create_server(fixture.root, maintainer_release_paths=[fixture.path])
        original = ReviewChoiceLibrary._download
        failed = []
        def temporarily_unavailable(library, job, result, snapshot):
            if result['id'] == fixture.ids[0] and not failed:
                failed.append(result['id'])
                raise OSError('temporarily unavailable')
            return original(library, job, result, snapshot)
        async def journey():
            self.assertEqual((await server.tools['resume_maintainer_release'](
                fixture.key, local_repository=str(fixture.repo)))['status'], 'scheduled')
            for _ in range(300):
                progress = await server.tools['get_maintainer_acquisition_progress'](fixture.key)
                if 'recovery_token' in progress: break
                await asyncio.sleep(0.02)
            self.assertEqual(progress['acquisition_counts']['pending_retry'], 1)
            self.assertEqual(progress['acquisition_progress']['phase'], 'waiting_for_retry')
            bypass = await server.tools['resume_maintainer_release'](fixture.key, local_repository=str(fixture.repo))
            self.assertEqual(bypass['status'], 'review_required')
            started = await server.tools['start_maintainer_acquisition'](
                fixture.key, local_repository=str(fixture.repo), after_attempt=progress['recovery_token'])
            self.assertEqual(started['status'], 'scheduled')
            for _ in range(300):
                progress = await server.tools['get_maintainer_acquisition_progress'](fixture.key)
                if progress['acquisition_progress']['phase'] == 'complete': break
                await asyncio.sleep(0.02)
            self.assertEqual(progress['acquisition_counts']['success'], 4)
            self.assertEqual(progress['acquisition_counts']['pending_retry'], 0)
        with patch.object(ReviewChoiceLibrary, '_download', temporarily_unavailable):
            asyncio.run(journey())

    def test_unrecordable_final_failure_needs_inspection_instead_of_claiming_success(self):
        from ach.review_choice_library import ReviewChoiceLibrary
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.confirm(fixture.preview())
        with patch.dict(sys.modules, dict(zip(('mcp', 'mcp.server', 'mcp.server.fastmcp'), fake_mcp_modules()))):
            server = create_server(fixture.root, maintainer_release_paths=[fixture.path])
        original = ReviewChoiceLibrary.resume
        def fail_after_completion(library, *args, **kwargs):
            original(library, *args, **kwargs)
            raise OSError('synthetic final verification failure')
        async def journey():
            self.assertEqual((await server.tools['start_maintainer_acquisition'](
                fixture.key, local_repository=str(fixture.repo)))['status'], 'scheduled')
            for _ in range(300):
                result = await server.tools['get_maintainer_acquisition_progress'](fixture.key)
                if result.get('background_worker', {}).get('persisted') is False: break
                await asyncio.sleep(0.02)
            self.assertEqual(result['acquisition_progress']['phase'], 'worker_failed')
            self.assertFalse(result['background_worker']['persisted'])
            self.assertNotIn('recovery_token', result)
            checked = await server.tools['get_maintainer_library_status'](fixture.key)
            self.assertEqual(checked['acquisition_progress']['phase'], 'worker_failed')
            blocked = await server.tools['start_maintainer_acquisition'](fixture.key, local_repository=str(fixture.repo))
            self.assertEqual(blocked['status'], 'inspection_required')
            self.assertEqual(blocked['next_tool'], 'get_maintainer_library_status')
            library = ReviewChoiceLibrary(fixture.root)
            library._acquisition_progress(library._job(fixture.key), phase='scheduled',
                                          attempt_id='c' * 32, writer_attempt='c' * 32)
            next_attempt = await server.tools['get_maintainer_acquisition_progress'](fixture.key)
            self.assertEqual(next_attempt['acquisition_progress']['phase'], 'interrupted')
            self.assertNotIn('background_worker', next_attempt)
            await asyncio.to_thread(original, ReviewChoiceLibrary(fixture.root), fixture.key,
                                    local_repository=str(fixture.repo))
            current = await server.tools['get_maintainer_acquisition_progress'](fixture.key)
            self.assertEqual(current['acquisition_progress']['phase'], 'complete')
            self.assertNotIn('background_worker', current)
        with patch.object(ReviewChoiceLibrary, 'resume', fail_after_completion), \
             patch.object(ReviewChoiceLibrary, 'record_background_failure', side_effect=OSError('synthetic disk failure')):
            asyncio.run(journey())

    def test_failed_final_verification_survives_as_interrupted_without_failure_receipt(self):
        from ach.review_choice_library import ReviewChoiceLibrary
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.confirm(fixture.preview())
        with patch.dict(sys.modules, dict(zip(('mcp', 'mcp.server', 'mcp.server.fastmcp'), fake_mcp_modules()))):
            server = create_server(fixture.root, maintainer_release_paths=[fixture.path])
        async def journey():
            self.assertEqual((await server.tools['start_maintainer_acquisition'](
                fixture.key, local_repository=str(fixture.repo)))['status'], 'scheduled')
            for _ in range(300):
                result = await server.tools['get_maintainer_acquisition_progress'](fixture.key)
                if result.get('background_worker', {}).get('persisted') is False: break
                await asyncio.sleep(0.02)
            fresh = ReviewChoiceLibrary(fixture.root).progress(fixture.key)
            self.assertEqual(fresh['acquisition_progress']['phase'], 'interrupted')
            self.assertEqual(fresh['acquisition_progress']['interrupted_phase'], 'verifying_final')
            self.assertIn('recovery_token', fresh)
        with patch.object(ReviewChoiceLibrary, '_status', side_effect=OSError('synthetic final verification failure')), \
             patch.object(ReviewChoiceLibrary, 'record_background_failure', side_effect=OSError('synthetic disk failure')):
            asyncio.run(journey())

    def test_restricted_item_can_be_retried_only_after_review(self):
        from ach.release_session import ReleaseSession
        from ach.server.mcp_server import create_server
        from tests.test_maintainer_library import commit
        from tests.test_mcp_server import fake_mcp_modules
        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        (fixture.repo / fixture.ids[0] / 'binary.bin').write_bytes(
            b'version https://git-lfs.github.com/spec/v1\noid sha256:' + b'a' * 64 + b'\nsize 999\n')
        sha = commit(fixture.repo)
        fixture.catalog['source']['commit'] = sha
        for item in fixture.catalog['items']:
            item['review_version'] = sha
        fixture.manifest = build_review_release(fixture.catalog, release_id='restricted',
                                                publisher='Fixture', statement='Synthetic source')
        fixture.key = digest(fixture.manifest)
        fixture.path.write_text(json.dumps(fixture.manifest))
        fixture.session = ReleaseSession(fixture.root, [fixture.path])
        fixture.confirm(fixture.preview())
        with patch.dict(sys.modules, dict(zip(('mcp', 'mcp.server', 'mcp.server.fastmcp'), fake_mcp_modules()))):
            server = create_server(fixture.root, maintainer_release_paths=[fixture.path])
        async def finished():
            for _ in range(300):
                result = await server.tools['get_maintainer_acquisition_progress'](fixture.key)
                if result['acquisition_progress']['phase'] == 'complete_with_restrictions' and 'recovery_token' in result:
                    return result
                await asyncio.sleep(0.02)
            self.fail('restricted acquisition did not finish')
        async def journey():
            self.assertEqual((await server.tools['start_maintainer_acquisition'](
                fixture.key, local_repository=str(fixture.repo)))['status'], 'scheduled')
            first = await finished()
            self.assertEqual(first['acquisition_counts']['restricted'], 1)
            self.assertEqual((await server.tools['resume_maintainer_release'](
                fixture.key, local_repository=str(fixture.repo)))['status'], 'review_required')
            self.assertEqual((await server.tools['resume_maintainer_release'](
                fixture.key, local_repository=str(fixture.repo), after_attempt=first['recovery_token']))['status'], 'scheduled')
            second = await finished()
            self.assertEqual(second['acquisition_counts']['restricted'], 1)
            self.assertEqual(second['acquisition_counts']['success'], 3)
            self.assertNotEqual(second['recovery_token'], first['recovery_token'])
            self.assertEqual((await server.tools['start_maintainer_acquisition'](
                fixture.key, local_repository=str(fixture.repo), after_attempt=first['recovery_token']))['status'], 'stale_recovery')
        asyncio.run(journey())

    def test_two_servers_cannot_resume_a_scheduled_job_twice(self):
        from ach.review_choice_library import ReviewChoiceLibrary
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.confirm(fixture.preview())
        with patch.dict(sys.modules, dict(zip(('mcp', 'mcp.server', 'mcp.server.fastmcp'), fake_mcp_modules()))):
            first = create_server(fixture.root, maintainer_release_paths=[fixture.path])
            second = create_server(fixture.root, maintainer_release_paths=[fixture.path])
        entered, release = threading.Event(), threading.Event()
        original = ReviewChoiceLibrary.resume
        def paused_resume(library, *args, **kwargs):
            entered.set()
            if not release.wait(10): raise TimeoutError('synthetic start barrier')
            return original(library, *args, **kwargs)
        async def journey():
            try:
                started = await first.tools['start_maintainer_acquisition'](fixture.key, local_repository=str(fixture.repo))
                self.assertEqual(started['status'], 'scheduled')
                self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                progress = await second.tools['get_maintainer_acquisition_progress'](fixture.key)
                self.assertEqual(progress['acquisition_progress']['phase'], 'scheduled')
                self.assertNotIn('recovery_token', progress)
                duplicate = await second.tools['start_maintainer_acquisition'](fixture.key, local_repository=str(fixture.repo))
                self.assertIn(duplicate['status'], ('already_running', 'writer_busy_or_unknown'))
            finally:
                release.set()
            for _ in range(300):
                progress = await first.tools['get_maintainer_acquisition_progress'](fixture.key)
                if progress['acquisition_progress']['phase'] == 'complete': break
                await asyncio.sleep(0.02)
            self.assertEqual(progress['acquisition_counts']['success'], 4)
        with patch.object(ReviewChoiceLibrary, 'resume', paused_resume):
            asyncio.run(journey())

    def test_background_local_source_invalid_remote_option_is_explained(self):
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.confirm(fixture.preview())
        with patch.dict(sys.modules, dict(zip(('mcp', 'mcp.server', 'mcp.server.fastmcp'), fake_mcp_modules()))):
            server = create_server(fixture.root, maintainer_release_paths=[fixture.path])

        async def journey():
            result = await server.tools['start_maintainer_acquisition'](fixture.key, fetch_remote=True)
            self.assertEqual(result['status'], 'scheduled')
            for _ in range(200):
                progress = await server.tools['get_maintainer_acquisition_progress'](fixture.key)
                if progress.get('background_worker', {}).get('state') == 'failed': break
                await asyncio.sleep(0.01)
            self.assertEqual(progress['background_worker']['reason'], 'invalid_source_options')
            self.assertIn('本地来源', progress['background_worker']['message'])
        asyncio.run(journey())

    def test_background_acquisition_survives_client_reconnect(self):
        if int(importlib.metadata.version('mcp').split('.')[0]) >= 2:
            import httpx2 as httpx
        else:
            import httpx
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.catalog['source']['repository'] = 'https://github.com/fixture/background'
        fixture.manifest = build_review_release(fixture.catalog, release_id='background', publisher='Fixture', statement='Synthetic transport only.')
        fixture.key = digest(fixture.manifest)
        fixture.path.write_text(json.dumps(fixture.manifest))
        fixture.confirm(fixture.preview())
        entered, release = fixture.base / 'entered', fixture.base / 'release'
        server_code = '''
import sys,time
from pathlib import Path
from ach.server import mcp_server
from ach.review_choice_library import ReviewChoiceLibrary
from ach.remote_git_source import RemoteFetchError
root, manifest, repo, entered, release = map(Path, sys.argv[1:6])
def transport(source, snapshot):
    count = int(entered.read_text()) + 1 if entered.exists() else 1
    entered.write_text(str(count))
    deadline = time.monotonic() + 20
    while not release.exists():
        if time.monotonic() > deadline: raise RuntimeError('synthetic barrier deadline')
        time.sleep(0.01)
    failed = release.with_name('failed-once')
    if not failed.exists():
        failed.write_text('failed')
        raise RemoteFetchError('network_unavailable', 'synthetic network failure')
    snapshot.acquire(repo)
def library(*args, **kwargs):
    return ReviewChoiceLibrary(*args, source_transport=transport, **kwargs)
mcp_server.ReviewChoiceLibrary = library
mcp_server.run_server(root, transport='streamable-http', host='127.0.0.1',
                      port=int(sys.argv[6]), maintainer_release_paths=[manifest])
'''
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        def launch():
            return subprocess.Popen([sys.executable, '-I', '-c', server_code,
                str(fixture.root), str(fixture.path), str(fixture.repo), str(entered), str(release), str(port)],
                env={k:v for k,v in os.environ.items() if k not in {'PYTHONHOME','PYTHONPATH'}},
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        def wait_for_server(process):
            for _ in range(100):
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=0.1): break
                except OSError:
                    if process.poll() is not None: self.fail('synthetic MCP server exited')
                    time.sleep(0.05)
            else:
                self.fail('synthetic MCP server did not start')
        process = launch()
        try:
            wait_for_server(process)
            async def journey():
                nonlocal process
                url = f'http://127.0.0.1:{port}/mcp'
                async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
                    async with streamable_http_client(url, http_client=client) as streams:
                        async with ClientSession(*streams[:2]) as session:
                            await session.initialize()
                            unknown = await session.call_tool('start_maintainer_acquisition', {'job_id': 'a' * 64, 'fetch_remote': True})
                            self.assertTrue(unknown.isError)
                            self.assertFalse(entered.exists())
                            invalid_args = {'job_id': fixture.key, 'local_repository': '/forbidden-override'}
                            simultaneous = await asyncio.gather(*(self.call(session, 'start_maintainer_acquisition', invalid_args) for _ in range(2)))
                            self.assertEqual([item['status'] for item in simultaneous].count('scheduled'), 1)
                            for _ in range(200):
                                progress = await self.call(session, 'get_maintainer_acquisition_progress', {'job_id': fixture.key})
                                if progress.get('background_worker', {}).get('state') == 'failed': break
                                await asyncio.sleep(0.02)
                            self.assertEqual(progress['background_worker']['reason'], 'source_override_refused')
                            recovery_token = progress['recovery_token']
                            self.assertEqual(len(recovery_token), 64)
                            duplicate = await self.call(session, 'start_maintainer_acquisition', invalid_args)
                            self.assertEqual(duplicate['status'], 'review_required')
                process.terminate()
                process.wait(timeout=5)
                process = launch()
                wait_for_server(process)
                async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
                    async with streamable_http_client(url, http_client=client) as streams:
                        async with ClientSession(*streams[:2]) as session:
                            await session.initialize()
                            progress = await self.call(session, 'get_maintainer_acquisition_progress', {'job_id': fixture.key})
                            self.assertEqual(progress['background_worker']['reason'], 'source_override_refused')
                            self.assertEqual(progress['recovery_token'], recovery_token)
                            args = {'job_id': fixture.key, 'fetch_remote': True, 'after_attempt': recovery_token}
                            started = await asyncio.wait_for(self.call(session, 'start_maintainer_acquisition', args), 2)
                            self.assertEqual(started['status'], 'scheduled')
                            for _ in range(200):
                                if entered.exists(): break
                                await asyncio.sleep(0.01)
                            self.assertTrue(entered.exists())
                            progress = await self.call(session, 'get_maintainer_acquisition_progress', {'job_id': fixture.key})
                            self.assertEqual(progress['acquisition_progress']['phase'], 'fetching_snapshot')
                            self.assertTrue(progress['acquisition_progress']['writer_active'])
                            duplicate = await self.call(session, 'start_maintainer_acquisition', args)
                            self.assertEqual(duplicate['status'], 'already_running')
                    async with streamable_http_client(url, http_client=client) as streams:
                        async with ClientSession(*streams[:2]) as session:
                            await session.initialize()
                            progress = await self.call(session, 'get_maintainer_acquisition_progress', {'job_id': fixture.key})
                            self.assertEqual(progress['acquisition_progress']['phase'], 'fetching_snapshot')
                            self.assertEqual(progress['acquisition_progress']['attempt_id'], started['attempt_id'])
                process.terminate()
                process.wait(timeout=5)
                process = launch()
                wait_for_server(process)
                async with httpx.AsyncClient(trust_env=False, timeout=10) as client:
                    async with streamable_http_client(url, http_client=client) as streams:
                        async with ClientSession(*streams[:2]) as session:
                            await session.initialize()
                            progress = await self.call(session, 'get_maintainer_acquisition_progress', {'job_id': fixture.key})
                            self.assertEqual(progress['acquisition_progress']['phase'], 'interrupted')
                            self.assertEqual((await self.call(session, 'start_maintainer_acquisition', args))['status'], 'stale_recovery')
                            resumed = {'job_id': fixture.key, 'fetch_remote': True, 'after_attempt': progress['recovery_token']}
                            self.assertEqual((await self.call(session, 'start_maintainer_acquisition', resumed))['status'], 'scheduled')
                            for _ in range(200):
                                if entered.read_text() == '2': break
                                await asyncio.sleep(0.01)
                            self.assertEqual(entered.read_text(), '2')
                            release.write_text('continue synthetic transport')
                            for _ in range(300):
                                progress = await self.call(session, 'get_maintainer_acquisition_progress', {'job_id': fixture.key})
                                if (progress['acquisition_progress']['phase'] == 'waiting_for_retry'
                                        and 'recovery_token' in progress): break
                                await asyncio.sleep(0.05)
                            self.assertEqual(progress['acquisition_progress']['source_status'], 'network_unavailable')
                            replay = await self.call(session, 'start_maintainer_acquisition', resumed)
                            self.assertEqual(replay['status'], 'stale_recovery')
                            self.assertEqual(entered.read_text(), '2')
                            retry = {'job_id': fixture.key, 'fetch_remote': True, 'after_attempt': progress['recovery_token']}
                            self.assertEqual((await self.call(session, 'start_maintainer_acquisition', retry))['status'], 'scheduled')
                            for _ in range(300):
                                progress = await self.call(session, 'get_maintainer_acquisition_progress', {'job_id': fixture.key})
                                if (progress['acquisition_progress']['phase'] == 'complete'
                                        and not progress['acquisition_progress']['writer_active']
                                        and 'background_worker' not in progress): break
                                await asyncio.sleep(0.05)
                            self.assertEqual(progress['acquisition_progress']['phase'], 'complete')
                            self.assertEqual(progress['acquisition_counts']['success'], 4)
                            self.assertFalse(progress['filesystem_verified'])
                            self.assertNotIn('recovery_token', progress)
                            replay = await self.call(session, 'start_maintainer_acquisition', retry)
                            self.assertEqual(replay['status'], 'already_complete')
                            self.assertEqual(entered.read_text(), '3')
            asyncio.run(journey())
        finally:
            release.write_text('stop synthetic barrier')
            process.terminate()
            try: process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)

    def test_one_connection_can_query_progress_while_resume_is_running(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        fixture = fixtures.ReviewChoiceSessionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.catalog['source']['repository'] = 'https://github.com/fixture/progress'
        fixture.manifest = build_review_release(fixture.catalog, release_id='progress', publisher='Fixture', statement='Synthetic transport only.')
        fixture.key = digest(fixture.manifest)
        fixture.path.write_text(json.dumps(fixture.manifest))
        fixture.confirm(fixture.preview())
        entered, release = fixture.base / 'entered', fixture.base / 'release'
        server_code = '''
import sys,time
from pathlib import Path
from ach.server import mcp_server
from ach.review_choice_library import ReviewChoiceLibrary
root, manifest, repo, entered, release = map(Path, sys.argv[1:])
def transport(source, snapshot):
    entered.write_text('transport entered')
    deadline=time.monotonic()+15
    while not release.exists():
        if time.monotonic()>deadline: raise RuntimeError('synthetic barrier deadline')
        time.sleep(0.01)
    snapshot.acquire(repo)
def library(*args, **kwargs):
    return ReviewChoiceLibrary(*args, source_transport=transport, **kwargs)
mcp_server.ReviewChoiceLibrary=library
mcp_server.create_server(root,maintainer_release_paths=[manifest]).run(transport='stdio')
'''
        params = StdioServerParameters(command=sys.executable, args=['-I', '-c', server_code,
            str(fixture.root), str(fixture.path), str(fixture.repo), str(entered), str(release)],
            env={k:v for k,v in os.environ.items() if k not in {'PYTHONHOME','PYTHONPATH'}})
        async def journey():
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    work = asyncio.create_task(self.call(session, 'resume_maintainer_release', {
                        'job_id': fixture.key, 'fetch_remote': True}))
                    try:
                        for _ in range(200):
                            if entered.exists(): break
                            await asyncio.sleep(0.01)
                        self.assertTrue(entered.exists())
                        responsive = await session.call_tool('get_first_run_status', {}, read_timeout_seconds=timedelta(seconds=1))
                        self.assertFalse(responsive.isError)
                        progress = await self.call(session, 'get_maintainer_acquisition_progress', {'job_id': fixture.key})
                        self.assertFalse(progress['filesystem_verified'])
                        self.assertEqual(progress['acquisition_progress']['phase'], 'fetching_snapshot')
                        self.assertTrue(progress['acquisition_progress']['writer_active'])
                        self.assertEqual(progress['acquisition_counts']['success'], 0)
                    finally:
                        release.write_text('continue synthetic transport')
                        finished = await asyncio.wait_for(work, 15)
                    self.assertEqual(finished['status'], 'scheduled')
                    for _ in range(300):
                        progress = await self.call(session, 'get_maintainer_acquisition_progress', {'job_id': fixture.key})
                        if progress['acquisition_progress']['phase'] == 'complete' and 'background_worker' not in progress: break
                        await asyncio.sleep(0.02)
                    self.assertFalse(progress['filesystem_verified'])
                    self.assertEqual(progress['acquisition_progress']['phase'], 'complete')
                    self.assertEqual(progress['acquisition_counts']['success'], 4)
        asyncio.run(journey())
