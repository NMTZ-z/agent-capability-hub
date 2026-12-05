"""Resource failures use mocked transport and small original fixtures only."""
import errno
import hashlib
import json
from pathlib import Path
import signal
import socket
import subprocess
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

from ach.local_git_source import LocalGitSnapshot
from ach.remote_git_source import GitHTTPSFetcher, RemoteFetchError, SharedRemoteSnapshot, _run_fetch, _stream_identity
from ach.source_capacity import CapacityError, SourceBudget, MAX_SNAPSHOT_BYTES, MAX_CACHE_BYTES, MIN_FREE_BYTES
from tests.test_maintainer_library import synthetic, commit, git


class SourceCapacityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        original = subprocess.Popen
        def local_only(args, *rest, **kw):
            if isinstance(args, (str, bytes)) or 'fetch' in args:
                raise AssertionError('capacity tests never start network transport')
            return original(args, *rest, **kw)
        for guard in (patch('subprocess.Popen', side_effect=local_only),
                      patch.object(socket.socket, 'connect', side_effect=AssertionError('offline test')),
                      patch.object(socket.socket, 'connect_ex', side_effect=AssertionError('offline test'))):
            guard.start(); self.addCleanup(guard.stop)
        self.source = {'repository': 'https://github.com/ach-synthetic-fixture/capacity', 'commit': 'a'*40}

    def manager(self, transport):
        return SharedRemoteSnapshot(self.base / 'sources', self.source, transport=transport)

    def test_budget_is_bounded_by_free_fraction_cache_and_absolute_ceiling(self):
        for free, used, expected in [(80_000_000_000, 0, 1_000_000_000),
                                     (10_000_000_000, 0, 500_000_000),
                                     (80_000_000_000, 1_500_000_000, 500_000_000)]:
            with patch('ach.source_capacity.shutil.disk_usage', return_value=types.SimpleNamespace(free=free)), patch('ach.source_capacity.cache_bytes', return_value=used):
                budget = SourceBudget.plan(self.base)
                self.assertEqual(budget.snapshot_bytes, expected)
                self.assertLessEqual(expected, free//20)
                self.assertLessEqual(used+expected, MAX_CACHE_BYTES)
                self.assertLessEqual(expected, MAX_SNAPSHOT_BYTES)

    def test_capacity_preview_does_not_create_cache_or_claim_wire_size(self):
        path = self.base / 'not-created' / 'sources'
        preview = SourceBudget.preview(path)
        self.assertFalse(path.exists())
        self.assertEqual(preview['source_cache_bytes'], 0)
        self.assertGreater(preview['filesystem_free_bytes'], 0)
        self.assertGreater(preview['snapshot_budget_bytes'], 0)
        self.assertIsNone(preview['expected_wire_bytes'])

    def test_cache_symlink_makes_preview_structurally_restricted(self):
        sources = self.base / 'sources'; sources.mkdir()
        (sources / 'foreign').symlink_to(self.base)

        preview = SourceBudget.preview(sources)

        self.assertEqual(preview['status'], 'source_integrity_unavailable')
        self.assertEqual(preview['dimension'], 'cache_entry_integrity')
        self.assertIsNone(preview['source_cache_bytes'])
        self.assertIsNone(preview['source_cache_remaining_bytes'])
        self.assertIsNone(preview['snapshot_budget_bytes'])
        self.assertTrue((sources / 'foreign').is_symlink())
        self.assertEqual(preview['expected_wire_bytes_status'], 'unknown_before_fixed_snapshot')

    def test_low_disk_preflight_prevents_transport_and_publishes_nothing(self):
        transfer = Mock(); manager = self.manager(transfer)
        with patch('ach.source_capacity.shutil.disk_usage', return_value=types.SimpleNamespace(free=MIN_FREE_BYTES)):
            with self.assertRaises(RemoteFetchError) as caught: manager.acquire(allow_fetch=True)
        self.assertEqual(caught.exception.status, 'disk_insufficient'); transfer.assert_not_called()
        self.assertFalse(manager.cache.exists())
        self.assertEqual(list((manager.base/'transfers').iterdir()), [])

    def test_full_source_cache_preflight_is_capacity_not_network(self):
        transfer = Mock(); manager = self.manager(transfer)
        with patch('ach.source_capacity.cache_bytes', return_value=MAX_CACHE_BYTES):
            with self.assertRaises(RemoteFetchError) as caught: manager.acquire(allow_fetch=True)
        self.assertEqual(caught.exception.status, 'capacity_exceeded'); transfer.assert_not_called()
        self.assertEqual(caught.exception.diagnostic['category'], 'total_source_cache')

    def test_git_errors_classify_capacity_disk_network_and_unknown_separately(self):
        cases = [(b'fatal: write error: File too large', 'capacity_exceeded'),
                 (b'No space left on device', 'disk_insufficient'),
                 (b'Disk quota exceeded', 'disk_insufficient'),
                 (b'Could not resolve host: github.com', 'network_unavailable'),
                 (b'RPC failed; early EOF', 'network_unavailable'),
                 (b'Operation too slow. Less than 1 bytes/sec transferred the last 300 seconds', 'network_unavailable'),
                 (b'unknown local git failure', 'transport_failed')]
        for i, (message, expected) in enumerate(cases):
            def runner(args, **kw):
                kw['stderr'].write(message); return types.SimpleNamespace(returncode=128)
            manager = SharedRemoteSnapshot(self.base/str(i), self.source, transport=GitHTTPSFetcher(runner))
            with self.assertRaises(RemoteFetchError) as caught: manager.acquire(allow_fetch=True)
            error = caught.exception
            self.assertEqual(error.status, expected)
            self.assertEqual(error.diagnostic['git_exit_code'], 128)
            self.assertIn('budget', error.diagnostic)
            self.assertNotIn(message.decode(), json.dumps(error.receipt()))
            self.assertFalse(manager.cache.exists())
            self.assertEqual(list((manager.base/'transfers').iterdir()), [])

    def test_local_errno_is_not_misreported_as_network(self):
        for number, status in [(errno.ENOSPC, 'disk_insufficient'), (errno.EDQUOT, 'disk_insufficient'),
                               (errno.EFBIG, 'capacity_exceeded'), (errno.EACCES, 'local_io_failure')]:
            def runner(args, **kw): raise OSError(number, 'synthetic filesystem failure')
            manager = SharedRemoteSnapshot(self.base/str(number), self.source, transport=GitHTTPSFetcher(runner))
            with self.assertRaises(RemoteFetchError) as caught: manager.acquire(allow_fetch=True)
            self.assertEqual(caught.exception.status, status)
            self.assertFalse(manager.cache.exists())

    def test_monitor_aborts_process_group_on_capacity_or_disk_drop(self):
        for status in ['capacity_exceeded', 'disk_insufficient']:
            process = Mock(pid=999998); process.wait.return_value = -9
            guard = Mock(side_effect=[None, CapacityError(status, 'synthetic_limit')])
            with patch('ach.remote_git_source.subprocess.Popen', return_value=process), patch('ach.remote_git_source.os.killpg') as kill:
                with self.assertRaises(CapacityError) as caught:
                    _run_fetch(['synthetic'], env={}, cwd=self.base, stdout=None, stderr=None, timeout=60, guard=guard)
                self.assertEqual(caught.exception.status, status)
                kill.assert_called_once_with(999998, signal.SIGKILL)
                process.wait.assert_called_once_with()

    def test_monitor_preserves_total_timeout_and_cancellation(self):
        process = Mock(pid=999998); process.wait.return_value = -9
        with patch('ach.remote_git_source.subprocess.Popen', return_value=process), patch('ach.remote_git_source.os.killpg') as kill, patch('ach.remote_git_source.time.monotonic', side_effect=[0, 61]):
            with self.assertRaises(subprocess.TimeoutExpired):
                _run_fetch(['synthetic'], env={}, cwd=self.base, stdout=None, stderr=None, timeout=60, guard=lambda:None)
            kill.assert_called_once()
        process = Mock(pid=999998); process.wait.side_effect = [KeyboardInterrupt(), -9]
        with patch('ach.remote_git_source.subprocess.Popen', return_value=process), patch('ach.remote_git_source.os.killpg') as kill:
            with self.assertRaises(KeyboardInterrupt):
                _run_fetch(['synthetic'], env={}, cwd=self.base, stdout=None, stderr=None, timeout=60, guard=lambda:None)
            kill.assert_called_once()

    def test_monitor_checks_aggregate_growth_and_remaining_free_space(self):
        budget = SourceBudget(self.base, 80_000_000_000, 100, 1000, 100, 80_000_000_000)
        with patch('ach.source_capacity.cache_bytes', return_value=1101), patch('ach.source_capacity.shutil.disk_usage', return_value=types.SimpleNamespace(free=70_000_000_000)):
            with self.assertRaises(CapacityError) as caught: budget.check()
            self.assertEqual(caught.exception.dimension, 'transfer_aggregate_bytes')
        with patch('ach.source_capacity.cache_bytes', return_value=100), patch('ach.source_capacity.shutil.disk_usage', return_value=types.SimpleNamespace(free=MIN_FREE_BYTES-1)):
            with self.assertRaises(CapacityError) as caught: budget.check()
            self.assertEqual(caught.exception.status, 'disk_insufficient')

    def test_pack_identity_streaming_hash_and_limit(self):
        raw = b'original fixture\n' * 100000
        (self.base/'pack').mkdir(); (self.base/'pack/file.pack').write_bytes(raw)
        record = _stream_identity(self.base, 'pack/file.pack', len(raw))
        self.assertEqual(record['sha256'], hashlib.sha256(raw).hexdigest())
        self.assertEqual(record['bytes'], len(raw))
        with self.assertRaises(CapacityError): _stream_identity(self.base, 'pack/file.pack', len(raw)-1)

    def test_budget_receipt_cached_restart_and_source_limits(self):
        repo = self.base/'original'; manifest = synthetic(repo, 2); self.source['commit'] = manifest['source']['commit']
        calls = []
        def transfer(source, snapshot): calls.append(source); snapshot.acquire(repo)
        manager = self.manager(transfer); _, result = manager.acquire(allow_fetch=True)
        self.assertEqual(result['capacity_budget']['snapshot_bytes'], min(MAX_SNAPSHOT_BYTES, result['capacity_budget']['free_at_start']//20))
        record = json.loads((manager.cache/'ach-snapshot.json').read_text())
        self.assertLessEqual(record['capacity_budget']['snapshot_bytes'], record['capacity_budget']['free_at_start']//20)
        _, cached = self.manager(transfer).acquire()
        self.assertEqual(cached['status'], 'cached'); self.assertEqual(len(calls), 1)
        other = SharedRemoteSnapshot(self.base/'other', self.source, transport=transfer)
        with patch('ach.remote_git_source.MAX_EXPANDED_BYTES', 1):
            with self.assertRaises(RemoteFetchError) as caught: other.acquire(allow_fetch=True)
        self.assertEqual(caught.exception.status, 'capacity_exceeded')
        self.assertEqual(caught.exception.diagnostic['category'], 'expanded_snapshot_bytes')
        self.assertFalse(other.cache.exists())

    def test_large_opaque_source_object_does_not_expand_package_read_limit(self):
        repo = self.base/'original'; synthetic(repo, 2)
        (repo/'skills/sample-00/opaque.bin').write_bytes(b'x' * 8_000_001); commit(repo)
        self.source['commit'] = git(repo, 'rev-parse', 'HEAD')
        manager = self.manager(lambda source, snapshot:snapshot.acquire(repo))
        snapshot, _ = manager.acquire(allow_fetch=True)
        with self.assertRaises(ValueError): snapshot.package('skills/sample-00')
        self.assertEqual(len(snapshot.package('experts/sample-01')['complete_files']), 2)
