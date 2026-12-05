"""Real local HTTP sessions must not be disclosed in ACH server logs."""

import importlib.util
import io
import json
import logging
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from urllib.request import ProxyHandler, Request, build_opener


@unittest.skipUnless(importlib.util.find_spec('mcp'), 'optional MCP SDK not installed')
class HttpSessionPrivacyTests(unittest.TestCase):
    def test_session_creation_and_termination_logs_hide_session_id(self):
        import uvicorn
        from ach.server.mcp_server import create_server

        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            server = create_server(Path(temporary))
            server.settings.streamable_http_path = '/mcp'
            listener = socket.socket()
            listener.bind(('127.0.0.1', 0))
            listener.listen(16)
            url = f'http://127.0.0.1:{listener.getsockname()[1]}/mcp'
            opener = build_opener(ProxyHandler({}))
            runner = uvicorn.Server(uvicorn.Config(server.streamable_http_app(), log_level='error'))
            thread = threading.Thread(target=runner.run, kwargs={'sockets': [listener]}, daemon=True)
            with self.assertLogs('mcp.server.streamable_http_manager', level='INFO') as manager, \
                    self.assertLogs('mcp.server.streamable_http', level='INFO') as transport:
                thread.start()
                try:
                    deadline = time.monotonic() + 10
                    while not runner.started and time.monotonic() < deadline:
                        time.sleep(0.02)
                    self.assertTrue(runner.started)
                    request = Request(url, method='POST', headers={'Content-Type': 'application/json',
                                      'Accept': 'application/json, text/event-stream'}, data=json.dumps({
                        'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                            'protocolVersion': '2025-06-18', 'capabilities': {},
                            'clientInfo': {'name': 'session-privacy-check', 'version': '1'}}}).encode())
                    with opener.open(request, timeout=5) as response:
                        session_id = response.headers['mcp-session-id']
                        self.assertEqual(response.status, 200)
                    request = Request(url, method='DELETE', headers={'mcp-session-id': session_id,
                                      'mcp-protocol-version': '2025-06-18'})
                    with opener.open(request, timeout=5) as response:
                        self.assertEqual(response.status, 200)
                finally:
                    runner.should_exit = True
                    thread.join(timeout=10)
                    listener.close()
            self.assertFalse(thread.is_alive())
            self.assertTrue(session_id)
            self.assertTrue(any('Created new transport' in line for line in manager.output))
            self.assertTrue(any('Terminating session' in line for line in transport.output))
            self.assertNotIn(session_id, '\n'.join(manager.output + transport.output))

    def test_session_crash_log_preserves_error_without_exposing_session(self):
        from ach.server.mcp_server import create_server

        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            create_server(Path(temporary))
            session_id = 'd' * 32
            with self.assertLogs('mcp.server.streamable_http_manager', level='ERROR') as captured:
                try:
                    raise RuntimeError(f'connection failed for {session_id}')
                except RuntimeError:
                    logging.getLogger('mcp.server.streamable_http_manager').exception(f'Session {session_id} crashed')
            self.assertIn('connection failed', captured.output[0])
            self.assertIn('crashed', captured.output[0])
            self.assertNotIn(session_id, captured.output[0])

    def test_opaque_session_id_in_exception_is_hidden(self):
        from ach.server.mcp_server import create_server

        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            create_server(Path(temporary))
            session_id = 'opaque-session-token'
            with self.assertLogs('mcp.server.streamable_http_manager', level='ERROR') as captured:
                try:
                    raise RuntimeError(f'connection failed, session ID: {session_id}')
                except RuntimeError:
                    logging.getLogger('mcp.server.streamable_http_manager').exception('Connection crashed')
            self.assertIn('connection failed', captured.output[0])
            self.assertNotIn(session_id, captured.output[0])

    def test_sdk_child_logger_hides_opaque_session_id(self):
        from ach.server.mcp_server import create_server

        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        root.addHandler(handler)
        logger = logging.getLogger('mcp.server.streamable_http_manager.child')
        old_level = logger.level
        try:
            with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
                create_server(Path(temporary))
                session_id = 'session-with-opaque.value_123'
                logger.setLevel(logging.INFO)
                logger.info('Created new transport with session ID: %s', session_id)
                self.assertIn('Created new transport', stream.getvalue())
                self.assertNotIn(session_id, stream.getvalue())
        finally:
            root.removeHandler(handler)
            logger.setLevel(old_level)

    def test_redaction_keeps_the_session_log_readable(self):
        from ach.server.mcp_server import create_server

        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        root = logging.getLogger()
        root.addHandler(handler)
        logger = logging.getLogger('mcp.server.streamable_http_manager')
        old_level = logger.level
        logger.setLevel(logging.INFO)
        try:
            with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
                create_server(Path(temporary))
                logger.info('Created new transport with session ID: %s', 'd' * 32)
                self.assertEqual(stream.getvalue().strip(),
                                 'Created new transport with session ID: [session-redacted]')
        finally:
            root.removeHandler(handler)
            logger.setLevel(old_level)

    def test_sdk_structured_session_field_is_redacted(self):
        from ach.server.mcp_server import create_server

        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = Capture()
        root = logging.getLogger()
        root.addHandler(handler)
        logger = logging.getLogger('mcp.server.streamable_http_manager.child')
        old_level = logger.level
        try:
            with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
                create_server(Path(temporary))
                logger.setLevel(logging.INFO)
                logger.info('Connection accepted', extra={'session_id': 'opaque-session-token'})
                self.assertEqual(records[-1].getMessage(), 'Connection accepted')
                self.assertNotEqual(records[-1].session_id, 'opaque-session-token')
        finally:
            root.removeHandler(handler)
            logger.setLevel(old_level)

    def test_sdk_structured_message_keeps_its_shape_without_session_id(self):
        from ach.server.mcp_server import create_server

        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = Capture()
        root = logging.getLogger()
        root.addHandler(handler)
        logger = logging.getLogger('mcp.server.streamable_http_manager.child')
        old_level = logger.level
        try:
            with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
                create_server(Path(temporary))
                logger.setLevel(logging.INFO)
                logger.info({'event': 'Connection accepted', 'session_id': 'opaque-session-token'})
                self.assertIsInstance(records[-1].msg, dict)
                self.assertEqual(records[-1].msg['event'], 'Connection accepted')
                self.assertNotEqual(records[-1].msg['session_id'], 'opaque-session-token')
        finally:
            root.removeHandler(handler)
            logger.setLevel(old_level)

    def test_sdk_private_handler_hides_opaque_session_id(self):
        from ach.server.mcp_server import create_server

        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger = logging.getLogger('mcp.server.streamable_http_manager.private_child')
        old_level, old_propagate = logger.level, logger.propagate
        logger.setLevel(logging.INFO)
        logger.propagate = False
        logger.addHandler(handler)
        try:
            with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
                create_server(Path(temporary))
                session_id = 'opaque-session-token'
                logger.info('Terminating session: %s', session_id)
                self.assertIn('Terminating session', stream.getvalue())
                self.assertNotIn(session_id, stream.getvalue())
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)
            logger.propagate = old_propagate


if __name__ == '__main__':
    unittest.main()
