"""Synthetic session/CLI/MCP review-choice integration; no upstream execution."""
import asyncio
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

from ach.maintainer_results import digest
from ach.review_catalog import build_review_release
from ach.release_session import ReleaseSession
from tests.test_review_catalog import minimal_catalog
from tests.test_maintainer_library import git, commit, synthetic
from tests.test_release_session import Host


class ReviewChoiceSessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name).resolve()
        self.repo, self.root = self.base / 'source', self.base / 'data'
        self.repo.mkdir()
        git(self.repo, 'init', '--template=')
        c = minimal_catalog()
        for item in c['items']:
            folder = self.repo / item['asset_id']
            folder.mkdir(parents=True)
            guide = 'SKILL.md' if item['asset_id'].startswith('skills/') else 'PLAYBOOK.md'
            (folder / guide).write_text('# Synthetic guidance\nSummarize user material only.\n')
            (folder / 'binary.bin').write_bytes(b'\0complete inert attachment')
            (folder / 'never-run.py').write_text("raise RuntimeError('Fixture must not execute')\n")
        commit(self.repo)
        fixed = git(self.repo, 'rev-parse', 'HEAD').strip()
        c['source'] = {'repository': self.repo.as_uri(), 'commit': fixed}
        for item in c['items']:
            item['review_version'] = fixed
        self.catalog = c
        self.manifest = build_review_release(c, release_id='choice-session', publisher='Fixture', statement='Read remarks, then choose.')
        self.ids = [r['id'] for r in self.manifest['results']]
        self.key = digest(self.manifest)
        self.path = self.base / 'release.json'
        self.path.write_text(json.dumps(self.manifest))
        self.session = ReleaseSession(self.root, [self.path])
        self.host = Host()

    def preview(self, **kwargs):
        return self.session.preview(self.host, self.key, **kwargs)

    def confirm(self, p):
        return asyncio.run(self.session.confirm(self.host, p['preview_id']))

    def configured(self):
        self.assertEqual(self.confirm(self.preview())['status'], 'choice_recorded')
        result = self.session.review_library.resume(self.key, local_repository=str(self.repo))
        self.assertEqual(result['package_configured'], 4)
        return result

    def test_functional_catalog_uses_verified_purpose_and_preserves_review(self):
        guide = self.repo / 'skills/fixture-0/SKILL.md'
        guide.write_text('---\ndescription: Prepare a weekly report\ntriggers: [weekly report, 周报]\n---\nOriginal guide.\n')
        fixed = commit(self.repo)
        self.catalog['source']['commit'] = fixed
        for item in self.catalog['items']:
            item['review_version'] = fixed
        self.manifest = build_review_release(self.catalog, release_id='choice-session', publisher='Fixture', statement='Choose after reading.')
        self.key = digest(self.manifest)
        self.path.write_text(json.dumps(self.manifest))
        self.configured()
        review_before = self.session.items(self.key)
        cards = self.session.functional_catalog(self.key)['items']
        card = next(c for c in cards if c['id'] == 'fixture-0')
        self.assertEqual(card['description'], 'Prepare a weekly report')
        self.assertEqual(card['triggers'], ['weekly report', '周报'])
        self.assertEqual(card['source_metadata']['purpose_source'], 'package_frontmatter')
        self.assertEqual(card['catalog_status'], 'acquired')
        self.assertNotIn('body', card)
        self.assertNotIn('review', card)
        self.assertEqual(self.session.items(self.key), review_before)
        self.confirm(self.preview(operation='withdraw'))
        unavailable = self.session.functional_catalog(self.key)['items']
        self.assertTrue(all(c['catalog_status'] == 'unavailable' for c in unavailable))
        self.assertTrue(all(c['description'] == '' for c in unavailable))

    def test_discovery_selection_and_full_review_remarks_displayed(self):
        info = self.session.list_releases()['releases'][0]
        self.assertEqual(info['review_summary']['selectable_count'], 4)
        self.assertFalse(self.root.exists())
        page = self.session.items(self.key, 0, 4)
        self.assertTrue(all(i['user_selectable'] for i in page['items']))
        self.confirm(self.preview())
        display = json.loads(self.host.calls[-1][0].split('\n', 1)[1])
        expected = {i['id']: i['review'] for i in self.manifest['results']}
        self.assertEqual({i['id']: {k: i[k] for k in ('primary_conclusion', 'remark')}
                          for i in display['selected_review_remarks']}, expected)
        self.assertFalse((self.root / '.maintainer-library').exists())
        self.assertIs(self.session.job_library(self.key), self.session.review_library)

    def test_declined_choice_and_unavailable_host_do_not_copy(self):
        for action in ('decline', 'cancel'):
            self.host.action = action
            self.assertFalse(self.confirm(self.preview())['changed'])
            self.assertFalse(self.root.exists())
        self.host.client_capabilities = {}
        self.assertEqual(self.confirm(self.preview())['status'], 'confirmation_unavailable')
        self.assertFalse(self.root.exists())

    def test_wrong_host_binding_and_replay_rejected(self):
        p = self.preview()
        with self.assertRaises(ValueError):
            asyncio.run(self.session.confirm(Host(), p['preview_id']))
        self.host.reply = {'action': 'accept', 'content': {'confirm': True, 'choice_binding': 'wrong'}}
        self.assertEqual(self.confirm(p)['status'], 'confirmation_binding_mismatch')
        with self.assertRaises(ValueError):
            self.confirm(p)
        self.assertFalse(self.root.exists())

    def test_export_binds_subset_destination_and_preserves_binary(self):
        self.configured()
        dest = self.base / 'export'
        p = self.preview(operation='export', scope='selected', selected_ids=[self.ids[2]], destination=str(dest))
        p['destination'] = str(self.base / 'not-approved')  # returned object not authority
        p['selected_ids'].append(self.ids[0])
        result = self.confirm(p)
        self.assertTrue(result['outcome']['exported'])
        self.assertEqual((dest / self.ids[2] / 'binary.bin').read_bytes(), b'\0complete inert attachment')
        self.assertTrue((dest / self.ids[2] / 'never-run.py').is_file())
        self.assertFalse((dest / self.ids[0]).exists())
        self.assertFalse((self.base / 'not-approved').exists())
        display = json.loads(self.host.calls[-1][0].split('\n', 1)[1])
        self.assertEqual(display['destination'], str(dest))
        self.assertEqual(display['selected_ids'], [self.ids[2]])
        self.assertFalse(result['outcome']['execution_authorized'])

    def test_declined_export_no_copy_and_invalid_scope_rejected(self):
        self.configured()
        dest = self.base / 'declined-export'
        self.host.action = 'decline'
        result = self.confirm(self.preview(operation='export', scope='selected', selected_ids=[self.ids[0]], destination=str(dest)))
        self.assertFalse(result['changed'])
        self.assertFalse(dest.exists())
        with self.assertRaises(ValueError):
            self.preview(operation='export', scope='all', destination=str(dest))
        with self.assertRaises(ValueError):
            self.preview(operation='choose', destination=str(dest))

    def test_withdraw_blocks_new_export_not_previous_copy(self):
        self.configured()
        dest = self.base / 'old-export'
        self.confirm(self.preview(operation='export', scope='selected', selected_ids=[self.ids[0]], destination=str(dest)))
        stale = self.preview(operation='export', scope='selected', selected_ids=[self.ids[0]], destination=str(self.base / 'late'))
        self.assertEqual(self.confirm(self.preview(operation='withdraw'))['status'], 'choice_recorded')
        self.assertTrue((dest / self.ids[0] / 'binary.bin').exists())
        with self.assertRaises(ValueError):
            self.confirm(stale)
        with self.assertRaises(ValueError):
            self.session.review_library.read(self.ids[0].split('/')[1], 'skill')

    def test_legacy_schema_routes_to_legacy_library(self):
        legacy = synthetic(self.base / 'legacy-source', 2)
        path = self.base / 'legacy.json'
        path.write_text(json.dumps(legacy))
        product = ReleaseSession(self.root, [self.path, path])
        key = digest(legacy)
        p = product.preview(self.host, key)
        asyncio.run(product.confirm(self.host, p['preview_id']))
        self.assertIs(product.job_library(key), product.library)
        self.assertFalse((product.review_library._job(key) / 'manifest.json').exists())
        self.assertEqual(product.library.resume(key, local_repository=str(self.base / 'legacy-source'))['admitted'], 2)

    def test_cli_catalog_report_and_exclusive_write(self):
        from ach.cli import main
        cpath = self.base / 'catalog.json'
        cpath.write_text(json.dumps(self.catalog))
        destination = self.base / 'cli-release.json'
        args = ['review-catalog', '--catalog', str(cpath), '--write-release', str(destination)]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(args), 0)
        self.assertEqual(json.loads(output.getvalue())['total_assets'], 4)
        before = destination.read_bytes()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(main(args), 1)
        self.assertEqual(destination.read_bytes(), before)
        self.assertFalse(self.root.exists())

    def test_mcp_routes_review_selection_resume_and_export_preview(self):
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        with patch.dict(sys.modules, dict(zip(('mcp', 'mcp.server', 'mcp.server.fastmcp'), fake_mcp_modules()))):
            server = create_server(self.root, maintainer_release_paths=[self.path], codex_home=self.base / 'unused-home')
        tools, ctx = server.tools, types.SimpleNamespace(session=self.host)
        p = tools['preview_maintainer_release'](self.key, ctx=ctx)
        self.assertEqual(asyncio.run(tools['confirm_maintainer_release'](p['preview_id'], ctx=ctx))['status'], 'choice_recorded')
        result = asyncio.run(tools['resume_maintainer_release'](self.key, local_repository=str(self.repo)))
        self.assertEqual(result['status'], 'scheduled')
        for _ in range(300):
            progress = asyncio.run(tools['get_maintainer_acquisition_progress'](self.key))
            if progress['acquisition_progress']['phase'] == 'complete' and 'background_worker' not in progress: break
            time.sleep(0.02)
        self.assertEqual(progress['acquisition_counts']['success'], 4)
        self.assertEqual(asyncio.run(tools['get_maintainer_library_status'](self.key))['mode'], 'review_choice')
        p = tools['preview_maintainer_release'](self.key, scope='selected', selected_ids=[self.ids[0]],
                    operation='export', destination=str(self.base / 'mcp-export'), ctx=ctx)
        self.host.action = 'decline'
        self.assertFalse(asyncio.run(tools['confirm_maintainer_release'](p['preview_id'], ctx=ctx))['changed'])
        self.assertFalse((self.base / 'mcp-export').exists())
        self.assertFalse((self.base / 'unused-home').exists())


if __name__ == '__main__':
    unittest.main()
