"""Synthetic Git metadata and content only; no external requests or old reviews."""
import copy
import hashlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from ach.source_inventory import list_github_packages
from ach.server.mcp_server import create_server
from tests import test_github_package
COMMIT = test_github_package.COMMIT
from tests.test_mcp_server import fake_mcp_modules
from tests.test_reviewed_library import clean_review

URL = f"https://github.com/demo/repo/tree/{COMMIT}/skills"


class SourceInventoryTests(unittest.TestCase):
    def transport(self):
        data, calls, get = test_github_package.GitHubPackageTests().transport()
        original = data['/git/trees/' + 'c' * 40]['tree'][0]
        data['/git/trees/' + 'c' * 40]['tree'] = [
            {**original, 'path': f'demo-{i:02}'} for i in range(12)]
        return data, calls, get

    def server(self, root):
        with patch.dict(sys.modules, dict(zip(('mcp', 'mcp.server', 'mcp.server.fastmcp'), fake_mcp_modules()))):
            return create_server(root)

    def test_all_skills_pagination_is_metadata_only_and_not_ten_recommendations(self):
        _, calls, get = self.transport()
        with patch('ach.github_package._json_get', side_effect=get):
            pages = [list_github_packages(URL, offset=n, limit=5) for n in (0, 5, 10)]
        self.assertEqual([len(p['items']) for p in pages], [5, 5, 2])
        self.assertEqual([p['next_offset'] for p in pages], [5, 10, None])
        self.assertEqual(len({p['inventory_digest'] for p in pages}), 1)
        self.assertTrue(all(p['total'] == 12 and p['inventory_complete'] for p in pages))
        self.assertTrue(all(not p['package_bodies_downloaded'] and not p['formal_library_entry'] for p in pages))
        self.assertTrue(all(p['local_status_checked'] is False for p in pages))
        self.assertEqual(pages[0]['local_inventory_tool'], 'get_maintainer_library_status')
        self.assertIn('本地', pages[0]['scope'])
        self.assertFalse(any('/blobs/' in url for url in calls))

    def test_mcp_inventory_download_review_and_restart_do_not_auto_admit_all(self):
        _, _, get = self.transport()
        profile = {'source': {'repository': 'https://github.com/demo/repo', 'commit': COMMIT}}
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / 'fresh'
            server = self.server(root)
            contract = server.tools['get_package_import_contract']()
            self.assertTrue(contract['instance']['import_state_absent'])
            before = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()}
            with patch('ach.server.mcp_server.recommended_profile', return_value=profile), patch('ach.github_package._json_get', side_effect=get):
                listed = server.tools['list_source_packages']('skill', 0, 100)
                after = {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in root.rglob('*') if p.is_file()}
                self.assertEqual(before, after)
                prepared = [server.tools['prepare_package_import'](item['source_url'], 'skill') for item in listed['items']]
            self.assertEqual(len(prepared), 12)
            self.assertTrue(all(item['status'] == 'needs_review' for item in prepared))
            self.assertFalse((root / 'library').exists())
            self.assertFalse(server.tools['get_package_import_contract']()['instance']['import_state_absent'])
            packet = server.tools['get_package_review_request'](prepared[0]['import_id'])
            admitted = server.tools['submit_package_review'](prepared[0]['import_id'], clean_review(packet))
            self.assertEqual(admitted['status'], 'admitted')
            restarted = self.server(root)
            found = restarted.tools['search_capabilities']('supplied', types=['skill'])['items']
            self.assertEqual(len(found), 1)
            read = restarted.tools['read_reviewed_capability'](admitted['capability_id'], 'skill')
            self.assertFalse(read['execution_authorized'])
            self.assertIn('Use supplied text only', read['body'])

    def test_truncated_duplicate_or_unsafe_metadata_never_claims_complete_inventory(self):
        for case in ('truncated', 'duplicate', 'unsafe'):
            data, _, get = self.transport()
            collection = data['/git/trees/' + 'c' * 40]
            if case == 'truncated': collection['truncated'] = True
            if case == 'duplicate': collection['tree'].append(copy.deepcopy(collection['tree'][0]))
            if case == 'unsafe': collection['tree'][0]['path'] = '../escape'
            with self.subTest(case=case), patch('ach.github_package._json_get', side_effect=get):
                result = list_github_packages(URL)
                self.assertFalse(result['inventory_complete'])
                self.assertEqual(result['items'], [])

    def test_symlink_and_submodule_remain_visible_as_unsupported(self):
        data, _, get = self.transport()
        entries = data['/git/trees/' + 'c' * 40]['tree']
        entries.extend([{'path': 'link', 'sha': 'e'*40, 'mode': '120000', 'type': 'blob'},
                        {'path': 'submodule', 'sha': 'f'*40, 'mode': '160000', 'type': 'commit'}])
        with patch('ach.github_package._json_get', side_effect=get): result = list_github_packages(URL)
        unsupported = [item for item in result['items'] if item['status'] == 'unsupported']
        self.assertEqual(result['total'], 14)
        self.assertEqual(len(unsupported), 2)
        self.assertTrue(all(item['source_url'] is None for item in unsupported))

    def test_denial_stops_after_one_request(self):
        for code in (401, 403, 429):
            with self.subTest(code=code), patch('ach.github_package._json_get', side_effect=HTTPError('https://api.github.com', code, 'denied', {}, None)) as get:
                result = list_github_packages(URL)
                self.assertEqual(result['status'], 'access_denied')
                self.assertFalse(result['inventory_complete'])
                self.assertEqual(get.call_count, 1)

    def test_invalid_selection_has_no_network_request(self):
        with patch('ach.github_package._json_get') as get:
            for url, options in [(URL.replace(COMMIT, 'main'), {}), (URL, {'offset': -1}),
                                 (URL, {'limit': 101}), (URL, {'capability_type': 'expert'})]:
                self.assertEqual(list_github_packages(url, **options)['status'], 'unsupported')
            get.assert_not_called()
