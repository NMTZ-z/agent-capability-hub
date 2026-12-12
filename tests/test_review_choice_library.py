"""Synthetic review choices; no third-party scripts, credentials, or network."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from ach.maintainer_library import HostDecision
from ach.maintainer_results import digest
from ach.local_git_source import LocalGitSnapshot
from ach.review_catalog import build_review_release
from ach.review_choice_library import ReviewChoiceLibrary
from ach.review_package_source import _tree_oid
from tests.test_review_catalog import minimal_catalog
from tests.test_maintainer_library import git, commit


class ReviewChoiceLibraryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.base = Path(self.temporary.name).resolve()
        self.repo = self.base / 'source'; self.repo.mkdir()
        git(self.repo, 'init', '--template=')
        catalog = minimal_catalog()
        self.ids = [i['asset_id'] for i in catalog['items']]
        for n, item in enumerate(catalog['items']):
            folder = self.repo / item['asset_id']; folder.mkdir(parents=True)
            (folder / 'asset.bin').write_bytes(b'\x00binary')
            (folder / 'script.sh').write_text('#!/bin/sh\n# Inert fixture; never executed\n')
            (folder / 'script.sh').chmod(0o755)
            if n != 1:
                (folder / ('SKILL.md' if item['asset_id'].startswith('skills/') else 'PLAYBOOK.md')).write_text('# Original synthetic guide\n')
        sha = commit(self.repo)
        catalog['source'] = {'repository': self.repo.as_uri(), 'commit': sha}
        for item in catalog['items']:
            item['review_version'] = sha
        self.catalog = catalog
        self.manifest = build_review_release(catalog, release_id='fixture', publisher='Fixture', statement='Choose after reading remarks')
        self.root = self.base / 'data'
        self.requests = []
        self.service = ReviewChoiceLibrary(self.root, consent_handler=self.accept)

    def accept(self, request):
        self.requests.append(copy.deepcopy(request))
        return HostDecision(True, 'fixture-' + str(len(self.requests)))

    def configured(self, service=None, ids=None):
        service = service or self.service
        job = service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=ids or self.ids)['job_id']
        status = service.resume(job, local_repository=str(self.repo))
        self.assertEqual(status['package_configured'], len(ids or self.ids))
        return job

    def test_binary_executable_and_missing_guidance_are_complete_packages(self):
        job = self.configured()
        status = self.service.status(job)
        self.assertEqual(status['guide_available'], 3)
        successful = next(i for i in status['items'] if i['id'] == self.ids[0])
        self.assertEqual(successful['acquisition_outcome'], 'success')
        self.assertEqual(successful['source_commit'], self.manifest['source']['commit'])
        self.assertEqual(successful['source_path'], self.ids[0])
        self.assertRegex(successful['content_identity'], r'^[0-9a-f]{40}$')
        self.assertEqual(successful['retained_file_count'], 3)
        self.assertGreater(successful['retained_bytes'], 0)
        missing = next(i for i in status['items'] if i['id'] == self.ids[1])
        self.assertTrue(missing['package_configured']); self.assertFalse(missing['guide_available'])
        with self.assertRaisesRegex(ValueError, 'guidance_unavailable'):
            self.service.read(self.ids[1].split('/')[1], 'expert')
        self.assertEqual(len(self.service.capabilities()), 3)
        read = self.service.read(self.ids[0].split('/')[1], 'skill')
        self.assertEqual(set(read['files']), {'SKILL.md'})
        self.assertNotIn('asset.bin', read['body'])
        out = self.service.export(job, selected_ids=self.ids, destination=str(self.base / 'export'))
        self.assertTrue(out['exported'])
        for item in self.ids:
            self.assertEqual((self.base / 'export' / item / 'asset.bin').read_bytes(), b'\x00binary')
            self.assertTrue((self.base / 'export' / item / 'script.sh').stat().st_mode & 0o111)
        self.assertEqual(self.requests[-1]['operation'], 'export_review_choice')
        self.assertEqual(self.requests[-1]['selected_ids'], sorted(self.ids))
        self.assertFalse(out['execution_authorized']); self.assertFalse(out['host_registration_performed'])

    def test_existing_package_with_chinese_entry_can_be_read_after_upgrade(self):
        item_id = self.ids[1]
        folder = self.repo / item_id
        name = '中文-专家'
        (folder / '.codebuddy-plugin').mkdir()
        (folder / 'agents').mkdir()
        (folder / '.codebuddy-plugin/plugin.json').write_text(
            json.dumps({'agentName': name, 'agents': [f'./agents/{name}.md']}, ensure_ascii=False), encoding='utf-8')
        (folder / 'agents' / f'{name}.md').write_text('# Existing synthetic guidance\n', encoding='utf-8')
        sha = commit(self.repo)
        catalog = copy.deepcopy(self.catalog)
        catalog['source']['commit'] = sha
        for item in catalog['items']:
            item['review_version'] = sha
        self.manifest = build_review_release(catalog, release_id='chinese-entry', publisher='Fixture',
                                             statement='Select after review')
        job = self.configured(ids=[item_id])
        receipt_path = self.root / '.review-choice-library' / 'entries' / item_id / 'entry.json'
        receipt = json.loads(receipt_path.read_text())
        receipt['entry_path'] = None
        receipt['guidance_unavailable_reason'] = 'invalid Expert entry identifier'
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False), encoding='utf-8')
        original_receipt = receipt_path.read_bytes()

        library = ReviewChoiceLibrary(self.root)
        value = library.read('fixture-1', 'expert')

        self.assertIn('Existing synthetic guidance', value['body'])
        self.assertEqual(value['catalog_source_metadata']['purpose_evidence']['source_path'], f'agents/{name}.md')
        self.assertFalse(value['execution_authorized'])
        self.assertEqual(receipt_path.read_bytes(), original_receipt)
        self.assertEqual(library.status(job)['guide_available'], 1)
        receipt['guidance_unavailable_reason'] = 'different historical issue'
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'primary guidance selection changed'):
            library.read('fixture-1', 'expert')

    def test_public_library_status_uses_one_batched_inventory_per_validation_pass(self):
        job = self.configured()
        original = LocalGitSnapshot._git_bounded
        calls = []

        def count_inventory(snapshot, *args, **kwargs):
            calls.append(args)
            return original(snapshot, *args, **kwargs)

        with patch.object(LocalGitSnapshot, '_git_bounded', count_inventory):
            status = ReviewChoiceLibrary(self.root).status(job)

        self.assertEqual(status['package_configured'], len(self.ids))
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(args[0] == 'ls-tree' for args in calls))

    def test_resume_defers_existing_packages_to_final_verification(self):
        job = self.service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids)['job_id']
        self.service.resume(job, local_repository=str(self.repo), max_items=3)
        existing = [item for item in self.ids if self.service._entry(item).exists()]
        self.assertEqual(len(existing), 3)
        damaged = self.service._entry(existing[0]) / 'complete' / 'asset.bin'
        damaged.write_bytes(b'synthetic damage')
        original = ReviewChoiceLibrary._verify_complete
        checks = []
        def observed(library, item_id, job_id, manifest, selection):
            phase = library._read_json(library._job(job_id) / 'progress.json')['_acquisition']['phase']
            checks.append((item_id, phase))
            return original(library, item_id, job_id, manifest, selection)
        with patch.object(ReviewChoiceLibrary, '_verify_complete', observed):
            status = self.service.resume(job, local_repository=str(self.repo))
        self.assertEqual(len(checks), 4)
        self.assertTrue(all(phase == 'verifying_final' for _, phase in checks))
        self.assertEqual(status['acquisition_counts']['failed'], 1)
        self.assertEqual(status['acquisition_progress']['phase'], 'completed_with_errors')
        self.assertEqual(damaged.read_bytes(), b'synthetic damage')

    def test_catalog_uses_declared_package_metadata_and_keeps_review_remarks_out(self):
        (self.repo / self.ids[0] / 'SKILL.md').write_text(
            "---\nname: weekly-report\ndescription: 用会议纪要整理周报和行动项，in English prepare weekly reports and action items\n"
            "triggers: [周报, weekly report, action items]\nversion: 2.3.1\n"
            "dependencies: [python>=3.12]\ncompatibility: [codex, hermes]\n---\n"
            "# Guidance\nUse the meeting notes to prepare a weekly report.\n",
            encoding='utf-8')
        (self.repo / self.ids[1] / 'PLAYBOOK.md').write_text(
            "---\ndescription: Extract decisions from meeting notes\n"
            "triggers: [meeting minutes, meeting notes]\nversion: 1.0.0\n---\n# Guidance\n",
            encoding='utf-8')
        sha = commit(self.repo); catalog = copy.deepcopy(self.catalog); catalog['source']['commit'] = sha
        for item in catalog['items']:
            item['review_version'] = sha
        self.manifest = build_review_release(catalog, release_id='metadata-fixture', publisher='Fixture',
                                             statement='Select after review')
        self.configured(ids=[self.ids[0], self.ids[1]])
        card = self.service.card('fixture-0', 'skill')
        self.assertEqual(card['description'], '用会议纪要整理周报和行动项，in English prepare weekly reports and action items')
        self.assertEqual(card['tags'], ['周报', 'weekly report', 'action items'])
        self.assertEqual(card['dependencies'], ['python>=3.12'])
        self.assertEqual(card['compatibility']['hosts'], ['codex', 'hermes'])
        self.assertEqual(card['version'], '2.3.1')
        self.assertEqual(card['source_metadata']['purpose_status'], 'declared')
        self.assertEqual([row['id'] for row in self.service.search('整理周报')], ['fixture-0'])
        self.assertEqual([row['id'] for row in self.service.search('weekly report')], ['fixture-0'])
        self.assertEqual([row['id'] for row in self.service.search('meeting notes')], ['fixture-1'])
        self.assertEqual([row['id'] for row in self.service.search('fixture-0')], ['fixture-0'])
        self.assertEqual(self.service.search('Original fixture assessment'), [])
        from ach.resolver import resolve_task
        capabilities = self.service.capabilities()
        self.assertEqual(resolve_task('请根据会议纪要整理周报和行动项', capabilities).selected[0].id, 'fixture-0')
        self.assertEqual(resolve_task('Prepare weekly reports and action items', capabilities).selected[0].id,
                         'fixture-0')
        self.assertEqual(resolve_task('Check compressed-air cavern fatigue life', capabilities).selected, ())
        from ach.purpose_catalog import build_review_choice_catalog
        directory = build_review_choice_catalog(self.manifest['catalog'], acquired=[self.service.read('fixture-0', 'skill')])
        self.assertEqual(len(directory), 4)
        self.assertEqual(directory[0]['source_metadata']['purpose_status'], 'declared')
        self.assertEqual(directory[0]['description'], card['description'])
        other_repository = copy.deepcopy(self.manifest['catalog'])
        other_repository['source']['repository'] = 'https://mirror.invalid/other'
        with self.assertRaisesRegex(ValueError, 'repository'):
            build_review_choice_catalog(other_repository, acquired=[self.service.read('fixture-0', 'skill')])

    def test_display_names_have_a_provenance_and_never_come_from_arbitrary_prose(self):
        from ach.server.mcp_server import create_server
        from tests.test_mcp_server import fake_mcp_modules
        skill = self.repo / self.ids[0] / 'SKILL.md'
        skill.write_text("---\ndisplay_name:\n  en: Test Helper\n  zh: 青芷\n"
                         "display_name_zh: 青芷\ndescription: 不是名称：普通描述。\n---\n# 其他名字")
        (self.repo / self.ids[1] / 'PLAYBOOK.md').write_text(
            "---\ndisplay_name_zh: 云笺\ndescription: 处理输入。\n---\n# 其他名字")
        sha = commit(self.repo)
        self.catalog['source']['commit'] = sha
        for item in self.catalog['items']:
            item['review_version'] = sha
        self.manifest = build_review_release(self.catalog, release_id='names', publisher='Fixture',
                                             statement='Select after review')
        self.configured(ids=self.ids[:2])
        modules = dict(zip(("mcp", "mcp.server", "mcp.server.fastmcp"), fake_mcp_modules()))
        with patch.dict(sys.modules, modules):
            tools = create_server(self.root).tools
        skill_card = tools["get_capability_card"]("fixture-0", "skill")
        self.assertEqual(skill_card["display_names"], ["Test Helper", "青芷"])
        self.assertEqual(tools["get_capability_card"]("fixture-1", "expert")["display_names"], ["云笺"])
        self.assertEqual([r["id"] for r in tools["search_capabilities"]("云笺")["items"]], ["fixture-1"])
        self.assertEqual(self.service.search("其他名字"), [])
        digest = self.service.card("fixture-0", "skill")["source_metadata"]["purpose_evidence"]["source_blob_oid"]
        extra = {"names": ["墨笺", "青芷"], "reference": "fixture"}
        with patch.dict("ach.review_choice_library._SOURCE_NAMES", {digest: extra}, clear=True):
            short = tools["search_capabilities"]("墨笺")["items"][0]
            self.assertEqual(short["display_names"], ["Test Helper", "青芷", "墨笺"])
            audit = tools["get_capability_card"]("fixture-0", "skill", detail="full")
            self.assertEqual(audit["source_metadata"]["name_reference"], "fixture")
            self.assertNotIn("墨笺", audit["source_metadata"]["display_names"])
        self.assertEqual(self.service.search("墨笺"), [])

    def test_search_finds_display_names_without_losing_profession_or_indexing_body(self):
        (self.repo / self.ids[0] / 'SKILL.md').write_text(
            "---\ndisplay_name: 青岚笔记\ndescription: '整理文字。\n  触发词：「青岚」。'\n---\n# 仅正文")
        (self.repo / self.ids[1] / 'PLAYBOOK.md').write_text(
            "---\ndisplayName:\n  zh: 青岚\n  en: Blue Haze\nprofession:\n  zh: 写作顾问\n---\n# 仅正文")
        sha = commit(self.repo)
        self.catalog['source']['commit'] = sha
        for item in self.catalog['items']:
            item['review_version'] = sha
        self.manifest = build_review_release(self.catalog, release_id='names', publisher='Fixture',
                                             statement='Select after review')
        self.configured(ids=self.ids[:2])
        self.assertEqual({c['id'] for c in self.service.search('青岚')}, {'fixture-0', 'fixture-1'})
        for query, expected in [('青岚笔记', 'fixture-0'), ('写作顾问', 'fixture-1'), ('Blue Haze', 'fixture-1')]:
            with self.subTest(query=query):
                self.assertEqual([c['id'] for c in self.service.search(query)], [expected])
        self.assertEqual(self.service.search('仅正文'), [])

    def test_display_name_alone_is_not_evidence_of_purpose(self):
        (self.repo / self.ids[0] / "SKILL.md").write_text("---\ndisplay_name: 青藤\n---\n# Guide")
        sha = commit(self.repo)
        self.catalog["source"]["commit"] = sha
        for item in self.catalog["items"]:
            item["review_version"] = sha
        self.manifest = build_review_release(self.catalog, release_id="names", publisher="Fixture",
                                             statement="Select after review")
        self.configured(ids=self.ids[:1])
        metadata = self.service.search("青藤")[0]["source_metadata"]
        self.assertEqual(metadata["purpose_status"], "unknown")
        self.assertEqual(metadata["purpose_evidence"]["fields"], [])

    def test_chinese_search_matches_related_terms_without_using_review_remarks(self):
        (self.repo / self.ids[0] / 'SKILL.md').write_text(
            '---\ndescription: 从会议转写中提取行动项\n---\n# Guidance\n', encoding='utf-8')
        (self.repo / self.ids[1] / 'PLAYBOOK.md').write_text(
            '---\ndescription: A股行情和个股估值分析\n---\n# Guidance\n', encoding='utf-8')
        sha = commit(self.repo)
        catalog = copy.deepcopy(self.catalog)
        catalog['source']['commit'] = sha
        for item in catalog['items']:
            item['review_version'] = sha
        self.manifest = build_review_release(catalog, release_id='chinese-search', publisher='Fixture',
                                             statement='Select after review')
        self.configured(ids=[self.ids[0], self.ids[1]])
        for query in ('会议纪要', '会议纪要整理', '整理会议纪要'):
            with self.subTest(query=query):
                self.assertEqual([r['id'] for r in self.service.search(query)], ['fixture-0'])
        self.assertEqual([r['id'] for r in self.service.search('股票分析')], ['fixture-1'])
        self.assertEqual(self.service.search('股票会议'), [])
        self.assertEqual(self.service.search('股票会议整理'), [])
        self.assertEqual(self.service.search('翻译会议纪要'), [])
        self.assertEqual(self.service.search('Original fixture assessment'), [])

    def test_missing_package_metadata_stays_unknown_in_the_catalog(self):
        self.configured(ids=[self.ids[0]])
        card = self.service.card('fixture-0', 'skill')
        self.assertEqual(card['description'], '')
        self.assertEqual(card['source_metadata']['purpose_status'], 'unknown')
        self.assertEqual(card['version'], self.manifest['source']['commit'])
        self.assertEqual(card['declared_version'], 'unknown')
        self.assertEqual([row['id'] for row in self.service.search('fixture-0')], ['fixture-0'])

    def test_lfs_limited_item_does_not_block_other_selected_assets(self):
        pointer = b'version https://git-lfs.github.com/spec/v1\noid sha256:' + b'a' * 64 + b'\nsize 999\n'
        (self.repo / self.ids[0] / 'large.bin').write_bytes(pointer)
        sha = commit(self.repo)
        catalog = copy.deepcopy(self.catalog); catalog['source']['commit'] = sha
        for item in catalog['items']:
            item['review_version'] = sha
        self.manifest = build_review_release(catalog, release_id='lfs-fixture', publisher='Fixture',
                                             statement='Include notes and unknowns')
        job = self.service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids)['job_id']

        status = self.service.resume(job, local_repository=str(self.repo))

        self.assertEqual(status['selected_total'], len(self.ids))
        self.assertEqual(status['acquisition_progress']['phase'], 'complete_with_restrictions')
        progress = self.service.progress(job)
        self.assertEqual(progress['acquisition_progress']['phase'], 'complete_with_restrictions')
        self.assertIn('recovery_token', progress)
        limited = next(i for i in status['items'] if i['id'] == self.ids[0])
        self.assertEqual(limited['acquisition_outcome'], 'restricted')
        self.assertIn('LFS pointer unsupported', limited['reason'])
        self.assertEqual(limited['source_file_count'], 4)
        self.assertGreater(limited['source_bytes'], 0)
        self.assertRegex(limited['content_identity'], r'^[0-9a-f]{40}$')
        successful = next(i for i in status['items'] if i['id'] == self.ids[2])
        self.assertEqual(successful['acquisition_outcome'], 'success')
        self.assertTrue(self.service.read(self.ids[2].split('/')[1], 'skill')['content_enabled'])
        _, saved_manifest, saved_selection = self.service._load(job)
        self.assertEqual(saved_selection['selected_ids'], sorted(self.ids))
        self.assertEqual(saved_manifest['results'], self.manifest['results'])

    def test_capacity_and_git_link_are_reported_as_restricted_items(self):
        (self.repo / self.ids[0] / 'oversized.bin').write_bytes(b'x' * 1000)
        (self.repo / self.ids[1] / 'linked-file').symlink_to('asset.bin')
        sha = commit(self.repo)
        catalog = copy.deepcopy(self.catalog); catalog['source']['commit'] = sha
        for item in catalog['items']:
            item['review_version'] = sha
        self.manifest = build_review_release(catalog, release_id='limited-fixture', publisher='Fixture',
                                             statement='Include remarks and unknown items')
        self.service = ReviewChoiceLibrary(self.root, consent_handler=self.accept,
                                           package_limits={'max_package_bytes': 100})
        job = self.service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids)['job_id']

        status = self.service.resume(job, local_repository=str(self.repo))

        limited = {item['id']: item for item in status['items']}
        self.assertEqual(limited[self.ids[0]]['acquisition_outcome'], 'restricted')
        self.assertIn('capacity', limited[self.ids[0]]['reason'])
        self.assertEqual(limited[self.ids[0]]['source_file_count'], 4)
        self.assertGreater(limited[self.ids[0]]['source_bytes'], 100)
        self.assertRegex(limited[self.ids[0]]['content_identity'], r'^[0-9a-f]{40}$')
        self.assertEqual(limited[self.ids[1]]['acquisition_outcome'], 'restricted')
        self.assertIn('links and submodules unsupported', limited[self.ids[1]]['reason'])
        self.assertEqual(limited[self.ids[2]]['acquisition_outcome'], 'success')
        self.assertEqual(status['acquisition_counts'], {'success': 2, 'pending_retry': 0, 'restricted': 2, 'failed': 0})

    def test_missing_fixed_source_package_is_failed_without_losing_successes(self):
        import shutil
        shutil.rmtree(self.repo / self.ids[0])
        sha = commit(self.repo)
        catalog = copy.deepcopy(self.catalog); catalog['source']['commit'] = sha
        for item in catalog['items']:
            item['review_version'] = sha
        self.manifest = build_review_release(catalog, release_id='missing-fixture', publisher='Fixture',
                                             statement='Include every selected item')
        job = self.service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids)['job_id']

        status = self.service.resume(job, local_repository=str(self.repo))

        failed = next(i for i in status['items'] if i['id'] == self.ids[0])
        self.assertEqual(failed['acquisition_outcome'], 'failed')
        self.assertIn('package directory missing', failed['reason'])
        successful = next(i for i in status['items'] if i['id'] == self.ids[2])
        self.assertEqual(successful['acquisition_outcome'], 'success')
        self.assertTrue(self.service.read(self.ids[2].split('/')[1], 'skill')['content_enabled'])
        self.assertEqual(status['selected_total'], len(self.ids))

    def test_remote_network_refusal_waits_for_an_explicit_retry(self):
        from ach.remote_git_source import RemoteFetchError
        catalog = copy.deepcopy(self.catalog)
        catalog['source'] = {'repository': 'https://github.com/fixture/workbuddy',
                             'commit': catalog['source']['commit']}
        for item in catalog['items']:
            item['review_version'] = catalog['source']['commit']
        manifest = build_review_release(catalog, release_id='network-fixture', publisher='Fixture',
                                        statement='Explicit retry only')
        calls = []
        def refused(source, snapshot, *, budget=None):
            calls.append(source)
            raise RemoteFetchError('network_unavailable', 'synthetic network refusal')
        service = ReviewChoiceLibrary(self.base / 'network-data', consent_handler=self.accept,
                                      source_transport=refused)
        job = service.choose(manifest, expected_digest=digest(manifest), selected_ids=self.ids)['job_id']

        status = service.resume(job, fetch_remote=True)

        self.assertEqual(len(calls), 1)
        self.assertEqual(status['acquisition_counts'], {'success': 0, 'pending_retry': len(self.ids), 'restricted': 0, 'failed': 0})
        self.assertFalse(status['last_acquisition']['automatic_retry'])

    def test_uncached_remote_source_waits_for_explicit_fetch(self):
        catalog = copy.deepcopy(self.catalog)
        catalog['source'] = {'repository': 'https://github.com/fixture/workbuddy',
                             'commit': catalog['source']['commit']}
        for item in catalog['items']:
            item['review_version'] = catalog['source']['commit']
        manifest = build_review_release(catalog, release_id='explicit-fetch-fixture', publisher='Fixture',
                                        statement='Do not fetch without explicit consent')
        calls = []
        def transport(source, snapshot, *, budget=None):
            calls.append(source)
            raise AssertionError('network transport must remain unused')
        service = ReviewChoiceLibrary(self.base / 'explicit-fetch-data', consent_handler=self.accept,
                                      source_transport=transport)
        job = service.choose(manifest, expected_digest=digest(manifest), selected_ids=self.ids)['job_id']

        status = service.resume(job)

        self.assertEqual(calls, [])
        self.assertEqual(status['last_acquisition']['status'], 'needs_explicit_fetch')
        self.assertEqual(status['acquisition_counts'], {'success': 0, 'pending_retry': len(self.ids), 'restricted': 0, 'failed': 0})
        self.assertTrue(all(item['state'] == 'pending_source' for item in status['items']))

    def test_legacy_item_progress_is_not_labeled_not_started(self):
        job = self.configured()
        path = self.root / '.review-choice-library/runs' / job / 'progress.json'
        legacy = json.loads(path.read_text())
        legacy.pop('_acquisition')
        path.write_text(json.dumps(legacy))
        before = path.read_bytes()
        for result in (self.service.progress(job), self.service.status(job)):
            self.assertEqual(result['acquisition_progress']['phase'], 'progress_metadata_unavailable')
            self.assertEqual(result['acquisition_counts']['success'], 4)
        self.assertEqual(path.read_bytes(), before)

    def test_preflight_status_is_read_only_and_reports_unknown_wire_size(self):
        catalog = copy.deepcopy(self.catalog)
        catalog['source'] = {'repository': 'https://github.com/fixture/workbuddy',
                             'commit': catalog['source']['commit']}
        for item in catalog['items']:
            item['review_version'] = catalog['source']['commit']
        manifest = build_review_release(catalog, release_id='preflight-fixture', publisher='Fixture',
                                        statement='Preflight must stay local and read-only')
        service = ReviewChoiceLibrary(self.base / 'preflight-data', consent_handler=self.accept,
                                      source_transport=lambda *args, **kwargs: self.fail('preflight fetched source'))
        job = service.choose(manifest, expected_digest=digest(manifest), selected_ids=self.ids)['job_id']
        sources = service.base / 'sources'
        self.assertFalse(sources.exists())

        status = service.status(job)

        preview = status['acquisition_preflight']['source_acquisition_capacity']
        self.assertGreater(preview['filesystem_free_bytes'], 0)
        self.assertEqual(preview['source_cache_bytes'], 0)
        self.assertGreater(preview['source_cache_limit_bytes'], 0)
        self.assertGreater(preview['free_space_reserve_bytes'], 0)
        self.assertIsNone(preview['expected_wire_bytes'])
        self.assertEqual(preview['expected_wire_bytes_status'], 'unknown_before_fixed_snapshot')
        self.assertFalse(sources.exists())

    def test_capacity_entry_limit_is_reported_as_restricted_without_fetching(self):
        catalog = copy.deepcopy(self.catalog)
        catalog['source'] = {'repository': 'https://github.com/fixture/workbuddy',
                             'commit': catalog['source']['commit']}
        for item in catalog['items']:
            item['review_version'] = catalog['source']['commit']
        manifest = build_review_release(catalog, release_id='cache-capacity-fixture', publisher='Fixture',
                                        statement='Stop before fetching when cache accounting is bounded')
        calls = []
        service = ReviewChoiceLibrary(self.base / 'cache-capacity-data', consent_handler=self.accept,
                                      source_transport=lambda *args, **kwargs: calls.append(args))
        job = service.choose(manifest, expected_digest=digest(manifest), selected_ids=self.ids)['job_id']
        sources = service.base / 'sources'; sources.mkdir()
        (sources / 'user-a').write_bytes(b'a')
        (sources / 'user-b').write_bytes(b'b')

        with patch('ach.source_capacity.MAX_CACHE_ENTRIES', 1):
            preflight = service.status(job)['acquisition_preflight']['source_acquisition_capacity']
            status = service.resume(job, fetch_remote=True)
            progress = service.progress(job)

        self.assertEqual(preflight['status'], 'capacity_exceeded')
        self.assertEqual(preflight['dimension'], 'cache_entry_count')
        self.assertGreater(preflight['filesystem_free_bytes'], 0)
        self.assertIsNone(preflight['source_cache_bytes'])
        self.assertIsNone(preflight['source_cache_remaining_bytes'])
        self.assertIsNone(preflight['snapshot_budget_bytes'])
        self.assertEqual(status['last_acquisition']['status'], 'capacity_exceeded')
        self.assertEqual(progress['acquisition_progress']['phase'], 'waiting_for_retry')
        self.assertEqual(progress['acquisition_counts']['restricted'], len(self.ids))
        self.assertEqual(calls, [])
        self.assertEqual((sources / 'user-a').read_bytes(), b'a')
        self.assertEqual((sources / 'user-b').read_bytes(), b'b')

    def test_status_and_progress_survive_source_cache_symlink(self):
        catalog = copy.deepcopy(self.catalog)
        catalog['source'] = {'repository': 'https://github.com/fixture/workbuddy',
                             'commit': catalog['source']['commit']}
        for item in catalog['items']:
            item['review_version'] = catalog['source']['commit']
        manifest = build_review_release(catalog, release_id='cache-link-fixture', publisher='Fixture',
                                        statement='Keep status available when cache integrity is uncertain')
        service = ReviewChoiceLibrary(self.base / 'cache-link-data', consent_handler=self.accept,
                                      source_transport=lambda *args, **kwargs: self.fail('transport must not run'))
        job = service.choose(manifest, expected_digest=digest(manifest), selected_ids=[self.ids[0]])['job_id']
        sources = service.base / 'sources'; sources.mkdir()
        (sources / 'foreign').symlink_to(self.base)

        status = service.status(job)
        progress = service.progress(job)
        self.assertEqual(status['acquisition_preflight']['source_acquisition_capacity']['status'],
                         'source_integrity_unavailable')
        self.assertIsNone(status['acquisition_preflight']['source_acquisition_capacity']['snapshot_budget_bytes'])
        self.assertEqual(progress['acquisition_preflight']['source_acquisition_capacity']['status'],
                         'source_integrity_unavailable')
        attempted = service.resume(job, fetch_remote=True)
        self.assertEqual(attempted['acquisition']['status'], 'source_integrity_unavailable')
        self.assertTrue((sources / 'foreign').is_symlink())

    def test_lightweight_progress_remains_available_while_full_status_requires_stable_state(self):
        catalog = copy.deepcopy(self.catalog)
        catalog['source'] = {'repository': 'https://github.com/fixture/workbuddy',
                             'commit': catalog['source']['commit']}
        for item in catalog['items']:
            item['review_version'] = catalog['source']['commit']
        manifest = build_review_release(catalog, release_id='progress-fixture', publisher='Fixture',
                                        statement='Track an in-progress snapshot')
        entered, release = threading.Event(), threading.Event()
        def transport(source, snapshot, *, budget=None):
            entered.set()
            if not release.wait(10):
                raise TimeoutError('test did not release injected transport')
            snapshot.acquire(self.repo)
        service = ReviewChoiceLibrary(self.base / 'progress-data', consent_handler=self.accept,
                                      source_transport=transport)
        job = service.choose(manifest, expected_digest=digest(manifest), selected_ids=self.ids)['job_id']
        failures = []
        worker = threading.Thread(target=lambda: self._capture_error(
            failures, lambda: service.resume(job, fetch_remote=True)))
        worker.start()
        try:
            self.assertTrue(entered.wait(5), 'injected source transport did not start')
            with self.assertRaisesRegex(ValueError, 'writer is active'):
                service.status(job)
            status = service.progress(job)
            self.assertFalse(status['filesystem_verified'])
            progress = status['acquisition_progress']
            self.assertEqual(progress['phase'], 'fetching_snapshot')
            self.assertIsNone(progress['current_item'])
            self.assertEqual(progress['packages_total'], len(self.ids))
            self.assertEqual(progress['packages_verified'], 0)
            self.assertTrue(progress['writer_active'])
        finally:
            release.set()
            worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])

    def test_progress_reports_current_package_materialization_without_claiming_admission(self):
        import ach.review_choice_library as choice_module
        entered, release = threading.Event(), threading.Event()
        original = choice_module.materialize_package
        def pause_after_file(snapshot, plan, destination, *, resume=False, progress=None):
            def report(item):
                if progress:
                    progress(item)
                if item['files_verified'] == 1:
                    entered.set()
                    if not release.wait(10):
                        raise TimeoutError('test did not release materialization')
            return original(snapshot, plan, destination, resume=resume, progress=report)
        service = ReviewChoiceLibrary(self.base / 'materializing-data', consent_handler=self.accept)
        job = service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=[self.ids[0]])['job_id']
        failures = []
        worker = threading.Thread(target=lambda: self._capture_error(
            failures, lambda: service.resume(job, local_repository=str(self.repo))))
        with patch.object(choice_module, 'materialize_package', side_effect=pause_after_file):
            worker.start()
            try:
                self.assertTrue(entered.wait(5), 'package materialization did not start')
                with self.assertRaisesRegex(ValueError, 'writer is active'):
                    service.status(job)
                status = service.progress(job)
                self.assertFalse(status['filesystem_verified'])
                progress = status['acquisition_progress']
                self.assertEqual(progress['phase'], 'materializing_package')
                self.assertEqual(progress['current_item'], self.ids[0])
                self.assertEqual(progress['current_package_files_verified'], 1)
                self.assertGreater(progress['current_package_bytes_verified'], 0)
                self.assertEqual(progress['packages_verified'], 0)
                self.assertTrue(progress['writer_active'])
                job_dir = service._job(job)
                before = {name: (job_dir / name).read_bytes() for name in ('manifest.json', 'trust.json', 'progress.json')}
                with patch.object(service, 'status', side_effect=AssertionError('progress must not revalidate packages')):
                    live = service.progress(job)
                self.assertFalse(live['filesystem_verified'])
                self.assertEqual(live['counts_basis'], 'persisted_acquisition_progress_not_revalidated')
                self.assertEqual(live['acquisition_progress']['phase'], 'materializing_package')
                self.assertEqual(live['acquisition_progress']['current_item'], self.ids[0])
                self.assertEqual(live['acquisition_counts']['success'], 0)
                self.assertEqual({name: (job_dir / name).read_bytes() for name in before}, before)
            finally:
                release.set()
                worker.join(15)
        self.assertFalse(worker.is_alive())
        self.assertEqual(failures, [])

    @staticmethod
    def _capture_error(errors, action):
        try:
            action()
        except BaseException as error:
            errors.append(error)

    def test_progress_handles_atomic_replacement_but_refuses_hardlinks(self):
        job = self.configured()
        progress = self.service._job(job) / 'progress.json'
        replacement = self.base / 'new-progress.json'
        replacement.write_bytes(progress.read_bytes())
        original_open = os.open
        replaced = []
        def replace_after_open(path, *args, **kwargs):
            descriptor = original_open(path, *args, **kwargs)
            if path == 'progress.json' and not replaced:
                os.replace(replacement, progress)
                replaced.append(True)
            return descriptor
        with patch('ach.local_git_source.os.open', side_effect=replace_after_open):
            result = self.service.progress(job)
        self.assertTrue(replaced)
        self.assertEqual(result['acquisition_counts']['success'], 4)
        os.link(progress, self.base / 'hardlinked-progress.json')
        with self.assertRaisesRegex(ValueError, 'non-hardlinked'):
            self.service.progress(job)

    def test_progress_does_not_report_interruption_when_writer_just_finished(self):
        job = self.configured()
        job_dir = self.service._job(job)
        self.service._acquisition_progress(job_dir, phase='acquiring_packages')
        def finish_before_lock_check():
            self.service._acquisition_progress(job_dir, phase='complete')
            return False
        with patch.object(self.service, '_writer_active', side_effect=finish_before_lock_check):
            result = self.service.progress(job)
        self.assertEqual(result['acquisition_progress']['phase'], 'complete')
        self.assertIsNone(result['acquisition_progress']['interrupted_phase'])

    def test_scheduled_job_without_writer_is_reported_as_interrupted(self):
        job = self.service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids)['job_id']
        self.service._acquisition_progress(self.service._job(job), phase='scheduled', attempt_id='synthetic')
        result = ReviewChoiceLibrary(self.root).progress(job)
        self.assertEqual(result['acquisition_progress']['phase'], 'interrupted')
        self.assertEqual(result['acquisition_progress']['interrupted_phase'], 'scheduled')
        self.assertEqual(result['acquisition_counts']['success'], 0)
        self.assertEqual(len(result['recovery_token']), 64)

    def test_background_failure_survives_restart_and_does_not_override_completion(self):
        job = self.configured()
        attempt_id = 'a' * 32
        self.service._acquisition_progress(self.service._job(job), phase='scheduled', attempt_id=attempt_id, writer_attempt=attempt_id)
        with self.service._locked():
            self.service.record_background_failure(job, attempt_id, 'writer_busy')
        result = ReviewChoiceLibrary(self.root).progress(job)
        self.assertEqual(result['acquisition_progress']['phase'], 'worker_failed')
        self.assertEqual(result['background_worker']['reason'], 'writer_busy')
        self.assertEqual(len(result['recovery_token']), 64)
        self.service._acquisition_progress(self.service._job(job), phase='acquiring_packages')
        advanced = ReviewChoiceLibrary(self.root).progress(job)
        self.assertEqual(advanced['acquisition_progress']['phase'], 'interrupted')
        self.assertNotIn('background_worker', advanced)
        self.service._acquisition_progress(self.service._job(job), phase='complete')
        completed = ReviewChoiceLibrary(self.root).progress(job)
        self.assertEqual(completed['acquisition_progress']['phase'], 'complete')
        self.assertNotIn('background_worker', completed)

    def test_background_failure_cannot_claim_another_writers_progress(self):
        job = self.service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids)['job_id']
        attempt_id = 'a' * 32
        job_dir = self.service._job(job)
        self.service._acquisition_progress(job_dir, phase='scheduled', attempt_id=attempt_id, writer_attempt=attempt_id)
        self.service._acquisition_progress(job_dir, phase='acquiring_packages')
        self.assertFalse(self.service.record_background_failure(job, attempt_id, 'unexpected_failure'))
        result = self.service.progress(job)
        self.assertEqual(result['acquisition_progress']['phase'], 'interrupted')
        self.assertNotIn('background_worker', result)

    def test_final_verification_failure_is_not_reported_as_success(self):
        job = self.configured()
        attempt_id = 'b' * 32
        job_dir = self.service._job(job)
        self.service._acquisition_progress(job_dir, phase='complete', attempt_id=attempt_id, writer_attempt=attempt_id)
        self.assertTrue(self.service.record_background_failure(job, attempt_id, 'unexpected_failure'))
        result = ReviewChoiceLibrary(self.root).progress(job)
        self.assertEqual(result['acquisition_progress']['phase'], 'worker_failed')
        self.assertEqual(result['background_worker']['reason'], 'unexpected_failure')
        self.assertIn('recovery_token', result)

    def test_final_verified_mismatch_is_persisted_in_progress(self):
        job = self.service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids)['job_id']
        original = ReviewChoiceLibrary._verify_complete
        def fail_one_final_check(library, item_id, job_id, manifest, selection):
            run = library._read_json(library._job(job_id) / 'progress.json')['_acquisition']
            if item_id == self.ids[0] and run['phase'] == 'verifying_final':
                raise ValueError('synthetic final binding mismatch')
            return original(library, item_id, job_id, manifest, selection)
        with patch.object(ReviewChoiceLibrary, '_verify_complete', fail_one_final_check):
            verified = self.service.resume(job, local_repository=str(self.repo))
        self.assertEqual(verified['acquisition_counts']['failed'], 1)
        current = ReviewChoiceLibrary(self.root).progress(job)
        self.assertEqual(current['acquisition_progress']['phase'], 'completed_with_errors')
        self.assertEqual(current['acquisition_counts']['failed'], 1)
        self.assertEqual(current['acquisition_counts']['success'], 3)
        self.assertIn('recovery_token', current)

    def test_process_interruption_reuses_verified_staging_files(self):
        job = self.service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids)['job_id']
        child = '''
import os, sys
import ach.review_choice_library as choice
original = choice.materialize_package
def stop_after_verified_file(*args, **kwargs):
    callback = kwargs['progress']
    def interrupt(progress):
        callback(progress)
        if progress['files_verified'] == 1:
            os._exit(73)
    return original(*args, **{**kwargs, 'progress': interrupt})
choice.materialize_package = stop_after_verified_file
choice.ReviewChoiceLibrary(sys.argv[1]).resume(sys.argv[2], local_repository=sys.argv[3])
'''
        result = subprocess.run([sys.executable, '-I', '-c', child, str(self.root), job, str(self.repo)],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 73, result.stderr)
        complete = list((self.service.base / 'staging').rglob('complete'))
        partial = [path for root in complete for path in root.rglob('*') if path.is_file()]
        self.assertEqual(len(partial), 1)
        inode = partial[0].stat().st_ino
        relative = partial[0].relative_to(complete[0])
        interrupted = self.service.status(job)['acquisition_progress']
        self.assertEqual(interrupted['phase'], 'interrupted')
        self.assertEqual(interrupted['interrupted_phase'], 'materializing_package')
        self.assertEqual(interrupted['current_item'], self.ids[0])

        resumed = ReviewChoiceLibrary(self.root).resume(job, local_repository=str(self.repo))

        self.assertEqual(resumed['package_configured'], len(self.ids))
        published = self.service._entry(self.ids[0]) / 'complete' / relative
        self.assertEqual(published.stat().st_ino, inode)
        finished = ReviewChoiceLibrary(self.root).status(job)['acquisition_progress']
        self.assertEqual(finished['phase'], 'complete')
        self.assertEqual(finished['packages_verified'], len(self.ids))

    def test_resume_recovers_after_transfer_link_publication_interruption(self):
        import ach.review_package_source as package_source
        ident = self.ids[0]
        job = self.service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=[ident])['job_id']
        link = os.link

        def interrupt_after_link(*args, **kwargs):
            if 'src_dir_fd' not in kwargs or 'dst_dir_fd' not in kwargs:
                return link(*args, **kwargs)
            link(*args, **kwargs)
            raise SystemExit('synthetic exit after transfer link publication')

        with patch.object(package_source.os, 'link', side_effect=interrupt_after_link):
            with self.assertRaisesRegex(SystemExit, 'after transfer link publication'):
                self.service.resume(job, local_repository=str(self.repo))

        complete = next((self.service.base / 'staging').rglob('complete'), None)
        self.assertIsNotNone(complete, str(list(self.base.rglob('*'))))
        transfer_dirs = list(complete.parent.glob('.ach-transfers-*'))
        self.assertEqual(len(transfer_dirs), 1)
        self.assertTrue(any(transfer_dirs[0].iterdir()))
        interrupted_file = next(path for path in complete.rglob('*') if path.is_file())
        relative = interrupted_file.relative_to(complete)
        inode = interrupted_file.stat().st_ino

        foreign = complete.parent / '.ach-transfers-foreign'
        foreign.mkdir()
        (foreign / 'keep.txt').write_text('preserve unrelated staging data')
        refused = self.service.resume(job, local_repository=str(self.repo))
        failed = next(item for item in refused['items'] if item['id'] == ident)
        self.assertEqual(failed['package_configured'], False)
        self.assertIn('unexpected staging entry content refused', failed['reason'])
        self.assertEqual((foreign / 'keep.txt').read_text(), 'preserve unrelated staging data')
        foreign.rename(self.base / 'preserved-foreign-staging')

        result = self.service.resume(job, local_repository=str(self.repo))
        self.assertEqual(result['package_configured'], 1)
        self.assertEqual((self.service._entry(ident) / 'complete' / relative).stat().st_ino, inode)
        self.assertEqual(self.service.status(job)['acquisition_counts']['success'], 1)

    def test_resume_repairs_progress_after_entry_publish_interruption(self):
        ident = self.ids[0]
        job = self.service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=[ident])['job_id']
        target = self.service._entry(ident)
        rename = os.rename
        def interrupt_after_publish(source, destination):
            rename(source, destination)
            if Path(destination) == target:
                raise SystemExit('synthetic exit after atomic entry publish')

        with patch('ach.review_choice_library.os.rename', side_effect=interrupt_after_publish):
            with self.assertRaisesRegex(SystemExit, 'after atomic entry publish'):
                self.service.resume(job, local_repository=str(self.repo))

        self.assertTrue(target.is_dir())
        self.assertEqual(self.service.status(job)['package_configured'], 1)
        before_repair = self.service.progress(job)
        self.assertEqual(before_repair['acquisition_counts']['success'], 0)
        self.assertEqual(before_repair['acquisition_counts']['pending_retry'], 1)

        resumed = ReviewChoiceLibrary(self.root).resume(job, local_repository=str(self.repo))
        repaired = ReviewChoiceLibrary(self.root).progress(job)

        self.assertEqual(resumed['package_configured'], 1)
        self.assertEqual(repaired['acquisition_progress']['phase'], 'complete')
        self.assertEqual(repaired['acquisition_progress']['packages_verified'], 1)
        self.assertEqual(repaired['acquisition_counts']['success'], 1)
        self.assertEqual(repaired['acquisition_counts']['pending_retry'], 0)

    def test_foreign_staging_identity_is_refused_and_preserved(self):
        job = self.service.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids)['job_id']
        result = next(item for item in self.manifest['results'] if item['id'] == self.ids[0])
        stage_parent = self.service.base / 'staging' / job
        stage = stage_parent / digest({'job_id': job, 'item_id': self.ids[0]})
        stage.mkdir(parents=True)
        (stage / 'stage.json').write_text(json.dumps({
            'schema': 'ach.review-choice-stage/1', 'job_id': job, 'item_id': self.ids[0],
            'result_digest': digest(result), 'plan_digest': '0' * 64}))
        note = stage / 'user-note.txt'; note.write_text('preserve foreign staging content')

        status = self.service.resume(job, local_repository=str(self.repo))

        failed = next(item for item in status['items'] if item['id'] == self.ids[0])
        self.assertEqual(failed['acquisition_outcome'], 'failed')
        self.assertIn('staging identity differs', failed['reason'])
        self.assertEqual(note.read_text(), 'preserve foreign staging content')
        self.assertEqual(status['acquisition_counts']['success'], len(self.ids) - 1)

    def test_larger_than_old_eight_mb_package(self):
        (self.repo / self.ids[0] / 'asset.bin').write_bytes(b'\x00png' * 2_300_000)
        sha = commit(self.repo); catalog = copy.deepcopy(self.catalog); catalog['source']['commit'] = sha
        for item in catalog['items']:
            item['review_version'] = sha
        self.manifest = build_review_release(catalog, release_id='large-fixture', publisher='Fixture', statement='Select complete package')
        job = self.configured(ids=[self.ids[0]])
        self.assertGreater(self.service.status(job)['items'][0]['retained_bytes'], 9_200_000)
        result = self.service.export(job, selected_ids=[self.ids[0]], destination=str(self.base / 'large-export'))
        self.assertTrue(result['exported'])
        self.assertEqual((self.base / 'large-export' / self.ids[0] / 'asset.bin').stat().st_size, 9_200_000)

    def test_same_bytes_export_resume_preserves_existing_inode(self):
        job = self.configured(); destination = self.base / 'export'
        self.assertTrue(self.service.export(job, selected_ids=self.ids, destination=str(destination))['exported'])
        path = destination / self.ids[0] / 'asset.bin'; inode = path.stat().st_ino
        self.assertTrue(self.service.export(job, selected_ids=self.ids, destination=str(destination))['exported'])
        self.assertEqual(path.stat().st_ino, inode)
        self.assertEqual(sum(r['operation'] == 'export_review_choice' for r in self.requests), 2)

    def test_existing_different_package_is_not_overwritten(self):
        job = self.configured(); destination = self.base / 'export'
        target = destination / self.ids[0]; target.mkdir(parents=True)
        (target / 'asset.bin').write_bytes(b'Unrelated existing data')
        result = self.service.export(job, selected_ids=[self.ids[0]], destination=str(destination))
        self.assertFalse(result['exported'])
        self.assertEqual((target / 'asset.bin').read_bytes(), b'Unrelated existing data')
        self.assertIn('overwrite refused', result['items'][0]['error'])

    def test_declined_selection_and_declined_export_do_not_copy(self):
        deny = lambda r: HostDecision(False, 'declined')
        denied = ReviewChoiceLibrary(self.base / 'denied-data', consent_handler=deny)
        job = denied.choose(self.manifest, expected_digest=digest(self.manifest), selected_ids=self.ids)['job_id']
        self.assertEqual(denied.resume(job, local_repository=str(self.repo))['package_configured'], 0)
        self.assertFalse((denied.base / 'entries').exists())
        job = self.configured()
        self.service.consent_handler = deny
        out = self.service.export(job, selected_ids=self.ids, destination=str(self.base / 'export'))
        self.assertFalse(out['exported']); self.assertFalse((self.base / 'export').exists())

    def test_withdraw_survives_restart_without_recalling_external_files(self):
        job = self.configured(); destination = self.base / 'export'
        self.service.export(job, selected_ids=self.ids, destination=str(destination))
        self.assertTrue(self.service.withdraw(job)['withdrawn'])
        restarted = ReviewChoiceLibrary(self.root, consent_handler=self.accept)
        self.assertEqual(restarted.status(job)['package_configured'], 0)
        with self.assertRaises(ValueError):
            restarted.read(self.ids[0].split('/')[1], 'skill')
        with self.assertRaises(ValueError):
            restarted.export(job, selected_ids=self.ids, destination=str(self.base / 'other'))
        self.assertTrue((destination / self.ids[0] / 'asset.bin').exists())
        self.assertTrue((self.service._entry(self.ids[0]) / 'complete' / 'asset.bin').exists())

    def test_custom_acquisition_limits_default_reader_and_fresh_export_budget(self):
        configured = ReviewChoiceLibrary(self.root, consent_handler=self.accept,
                                         package_limits={'max_files': 99, 'max_package_bytes': 999999, 'max_file_bytes': 99999})
        job = self.configured(configured)
        reader = ReviewChoiceLibrary(self.root, consent_handler=self.accept)
        self.assertEqual(reader.status(job)['package_configured'], 4)
        self.assertIn('Original', reader.read(self.ids[0].split('/')[1], 'skill')['body'])
        small_exporter = ReviewChoiceLibrary(self.root, consent_handler=self.accept, package_limits={'max_file_bytes': 2})
        self.assertIn('Original', small_exporter.read(self.ids[0].split('/')[1], 'skill')['body'])
        with self.assertRaisesRegex(ValueError, 'capacity'):
            small_exporter.export(job, selected_ids=[self.ids[0]], destination=str(self.base / 'too-small'))
        self.assertFalse((self.base / 'too-small').exists())

    def test_forged_receipt_and_bytes_cannot_replace_fixed_commit_tree(self):
        job = self.configured(); entry = self.service._entry(self.ids[0]); receipt_path = entry / 'entry.json'
        receipt = json.loads(receipt_path.read_text()); raw = b'# Forged synthetic guide\n'
        (entry / 'complete' / 'SKILL.md').write_bytes(raw)
        blob = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\x00' + raw).hexdigest()
        for f in receipt['source_plan']['files']:
            if f['path'] == 'SKILL.md': f.update(bytes=len(raw), blob_oid=blob)
        receipt['source_plan']['total_bytes'] = sum(f['bytes'] for f in receipt['source_plan']['files'])
        tree = _tree_oid(receipt['source_plan']['files'])
        receipt['source_plan']['source']['tree_oid'] = tree
        receipt['source_verified_at_acquisition']['tree_oid'] = tree
        for f in receipt['acquisition_inventory']:
            if f['path'] == 'SKILL.md': f.update(bytes=len(raw), blob_oid=blob, sha256=hashlib.sha256(raw).hexdigest())
        receipt_path.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, 'fixed-commit'):
            self.service.read(self.ids[0].split('/')[1], 'skill')
        row = next(i for i in self.service.status(job)['items'] if i['id'] == self.ids[0])
        self.assertFalse(row['package_configured'])

    def test_export_rechecks_revision_after_host_confirmation(self):
        job = self.configured()
        def race(request):
            ReviewChoiceLibrary(self.root, consent_handler=self.accept).withdraw(job)
            return HostDecision(True, 'stale-export-choice')
        self.service.consent_handler = race
        with self.assertRaisesRegex(ValueError, 'trust changed'):
            self.service.export(job, selected_ids=self.ids, destination=str(self.base / 'export'))
        self.assertFalse((self.base / 'export').exists())

    def test_symlink_destination_and_managed_overlap_refused(self):
        job = self.configured(); (self.base / 'real').mkdir(); (self.base / 'alias').symlink_to(self.base / 'real')
        for destination in [self.base / 'alias', self.root / 'export', self.repo / 'export']:
            with self.assertRaises(ValueError):
                self.service.export(job, selected_ids=self.ids, destination=str(destination))
