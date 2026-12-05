"""Original synthetic complete-package fixtures; no upstream/network/execution."""
import copy
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch
import subprocess
import sys

from ach.local_git_source import LocalGitSnapshot, LocalGitSnapshotQueryView
from ach.review_package_source import (preview_package, materialize_package,
    verify_package, copy_verified_package, validate_plan)
from tests.test_maintainer_library import git, commit


class ReviewPackageSourceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / 'repo'; self.repo.mkdir()
        git(self.repo,'init','--template=')
        self.package = self.repo/'skills/demo'; self.package.mkdir(parents=True)
        (self.package/'SKILL.md').write_text('Original guide.\n')
        (self.package/'a.c').write_bytes(b'\0\xffbinary')
        (self.package/'a').mkdir()
        (self.package/'a/deep.bin').write_bytes(b'\x00\x01\xff')
        (self.package/'a0').write_text('not a guide')
        script = self.package/'tool.sh'
        script.write_text('#!/bin/sh\nexit 91\n'); script.chmod(0o755)
        self.refresh()
        guard = patch('socket.socket.connect',side_effect=AssertionError('network forbidden'))
        guard.start(); self.addCleanup(guard.stop)

    def refresh(self):
        commit(self.repo)
        self.snapshot = LocalGitSnapshot(self.base/('cache-'+git(self.repo,'rev-parse','HEAD')),git(self.repo,'rev-parse','HEAD'))
        self.snapshot.acquire(self.repo)

    def test_complete_binary_nested_and_executable_bytes_without_execution(self):
        plan = preview_package(self.snapshot,'skills/demo')
        target = self.base/'configured'
        inventory = materialize_package(self.snapshot,plan,target)
        self.assertEqual(len(inventory),5)
        self.assertEqual(inventory,verify_package(target,plan))
        self.assertEqual(plan['source']['tree_oid'],git(self.repo,'rev-parse','HEAD:skills/demo'))
        for f in plan['files']:
            self.assertEqual((target/f['path']).read_bytes(),(self.package/f['path']).read_bytes())
        exported = self.base/'exported'
        self.assertEqual(inventory,copy_verified_package(target,plan,exported))
        with self.assertRaises(ValueError):
            materialize_package(self.snapshot,plan,target)

    def test_public_preview_batches_inventory_reads_and_preserves_exact_identity(self):
        special = self.package / 'folder with spaces' / '非 ASCII 文档.md'
        special.parent.mkdir()
        special.write_bytes(b'identity\x00bytes')
        self.refresh()
        original = self.snapshot._git
        original_bounded = self.snapshot._git_bounded
        calls = []
        bounded_calls = []

        def count_git(*args):
            calls.append(args)
            return original(*args)

        def count_bounded(*args, **kwargs):
            bounded_calls.append(args)
            return original_bounded(*args, **kwargs)

        with patch.object(self.snapshot, '_git', side_effect=count_git), \
                patch.object(self.snapshot, '_git_bounded', side_effect=count_bounded):
            plan = preview_package(self.snapshot, 'skills/demo')

        expected = {
            'path': 'folder with spaces/非 ASCII 文档.md', 'mode': '100644',
            'bytes': len(b'identity\x00bytes'),
            'blob_oid': git(self.repo, 'hash-object', str(special.relative_to(self.repo))),
        }
        self.assertIn(expected, plan['files'])
        self.assertEqual(plan['source']['tree_oid'], git(self.repo, 'rev-parse', 'HEAD:skills/demo'))
        self.assertLessEqual(len(calls), 8)
        self.assertEqual(len(bounded_calls), 1)
        self.assertEqual(bounded_calls[0][0], 'ls-tree')
        target = self.base / 'special-materialized'
        inventory = materialize_package(self.snapshot, plan, target)
        copied = target / expected['path']
        self.assertEqual(copied.read_bytes(), b'identity\x00bytes')
        self.assertIn(expected['path'], {item['path'] for item in inventory})

    def test_public_preview_rejects_bounded_inventory_output_overflow(self):
        import ach.review_package_source as package_source
        with patch.object(package_source, 'MAX_TREE_OUTPUT_BYTES', 10):
            with self.assertRaisesRegex(ValueError, 'tree inventory output limit'):
                preview_package(self.snapshot, 'skills/demo')

    def test_query_preview_preserves_shared_trees_special_paths_modes_and_limits(self):
        special = self.package / '空 格' / '非 ASCII 文档.md'
        special.parent.mkdir()
        special.write_bytes(b'identity\x00bytes')
        shutil.copytree(self.package, self.repo / 'experts' / 'same-content')
        self.refresh()
        view = LocalGitSnapshotQueryView(self.snapshot)

        for package_id in ('skills/demo', 'experts/same-content'):
            with self.subTest(package_id=package_id):
                plan = preview_package(view, package_id)
                self.assertEqual(plan, preview_package(self.snapshot, package_id))
                self.assertIn({'path': '空 格/非 ASCII 文档.md', 'mode': '100644', 'bytes': 14,
                               'blob_oid': git(self.repo, 'hash-object', str(special.relative_to(self.repo)))},
                              plan['files'])
                self.assertEqual(next(f['mode'] for f in plan['files'] if f['path'] == 'tool.sh'), '100755')

        import ach.review_package_source as package_source
        with patch.object(package_source, 'MAX_TREE_OUTPUT_BYTES', 10):
            with self.assertRaisesRegex(ValueError, 'tree inventory output limit'):
                preview_package(view, 'skills/demo')

        (self.package / 'tab\tline\n.md').write_bytes(b'unsafe name')
        self.refresh()
        for snapshot in (self.snapshot, LocalGitSnapshotQueryView(self.snapshot)):
            with self.assertRaisesRegex(ValueError, 'invalid fixed Git tree inventory record'):
                preview_package(snapshot, 'skills/demo')
        self.assertEqual(preview_package(LocalGitSnapshotQueryView(self.snapshot), 'experts/same-content'),
                         preview_package(self.snapshot, 'experts/same-content'))

    def test_query_preview_falls_back_when_whole_source_inventory_exceeds_cap(self):
        import ach.local_git_source as local_git_source
        expected = preview_package(self.snapshot, 'skills/demo')
        original = subprocess.Popen
        inventories = []

        def counted(command, **kwargs):
            if 'ls-tree' in command and '-l' in command:
                inventories.append(command)
            return original(command, **kwargs)

        with patch.object(local_git_source, 'MAX_TREE_OUTPUT_BYTES', 10), \
                patch('subprocess.Popen', side_effect=counted):
            actual = preview_package(LocalGitSnapshotQueryView(self.snapshot), 'skills/demo')

        self.assertEqual(actual, expected)
        self.assertEqual(len(inventories), 2)
        self.assertIn('-t', inventories[0])
        self.assertNotIn('-t', inventories[1])

    def test_public_preview_enforces_bounded_inventory_timeout(self):
        import ach.local_git_source as local_git_source
        original = subprocess.Popen

        def delayed_git(command, **kwargs):
            if 'ls-tree' in command:
                return original([sys.executable, '-c', 'import time; time.sleep(1)'], **kwargs)
            return original(command, **kwargs)

        with patch.object(local_git_source, 'GIT_COMMAND_TIMEOUT', 0.01), \
                patch.object(local_git_source.subprocess, 'Popen', side_effect=delayed_git):
            with self.assertRaises(subprocess.TimeoutExpired):
                preview_package(self.snapshot, 'skills/demo')

    def test_larger_than_old_eight_megabyte_package_supported(self):
        (self.package/'large.bin').write_bytes(b'x'*(9*1024**2))
        self.refresh()
        plan = preview_package(self.snapshot,'skills/demo')
        inventory = materialize_package(self.snapshot,plan,self.base/'large')
        self.assertGreater(sum(f['bytes'] for f in inventory),8*1024**2)

    def test_capacity_is_checked_before_destination_creation(self):
        for limits in ({'max_files':1},{'max_package_bytes':10},{'max_file_bytes':1}):
            with self.subTest(limits=limits),self.assertRaises(ValueError):
                preview_package(self.snapshot,'skills/demo',**limits)
        self.assertFalse((self.base/'target').exists())
        plan = preview_package(self.snapshot,'skills/demo')
        plan['limits']['max_package_bytes'] = 1
        with self.assertRaises(ValueError):
            materialize_package(self.snapshot,plan,self.base/'target')
        self.assertFalse((self.base/'target').exists())

    def test_plan_tree_and_bytes_tampering_rejected(self):
        plan = preview_package(self.snapshot,'skills/demo')
        target = self.base/'configured'
        materialize_package(self.snapshot,plan,target)
        (target/'SKILL.md').write_text('Changed guide.\n')
        with self.assertRaises(ValueError):
            verify_package(target,plan)
        bad = copy.deepcopy(plan)
        bad['files'][0]['blob_oid'] = '0'*40
        with self.assertRaises(ValueError):
            validate_plan(bad)
        with self.assertRaises(ValueError):
            copy_verified_package(target,plan,self.base/'copy')
        self.assertFalse((self.base/'copy').exists())

    def test_source_commit_and_path_mismatch_rejected_before_write(self):
        plan = preview_package(self.snapshot,'skills/demo')
        bad = copy.deepcopy(plan); bad['source']['commit'] = '0'*40
        with self.assertRaises(ValueError):
            materialize_package(self.snapshot,bad,self.base/'target')
        self.assertFalse((self.base/'target').exists())
        bad = copy.deepcopy(plan); bad['files'][0]['path'] = '../escape'
        with self.assertRaises(ValueError):
            validate_plan(bad)
        with self.assertRaises(ValueError):
            preview_package(self.snapshot,'skills/../../escape')

    def test_source_symlink_and_lfs_explicitly_unsupported(self):
        (self.package/'link').symlink_to('SKILL.md')
        self.refresh()
        with self.assertRaisesRegex(ValueError,'links'):
            preview_package(self.snapshot,'skills/demo')
        (self.package/'link').unlink()
        (self.package/'pointer').write_text('version https://git-lfs.github.com/spec/v1\noid sha256:abc\nsize 5\n')
        self.refresh()
        plan = preview_package(self.snapshot,'skills/demo')
        with self.assertRaisesRegex(ValueError,'LFS'):
            materialize_package(self.snapshot,plan,self.base/'lfs-staging')

    def test_extra_file_empty_directory_mode_and_hardlink_refused(self):
        plan = preview_package(self.snapshot,'skills/demo')
        target = self.base/'configured'; materialize_package(self.snapshot,plan,target)
        extra = target/'unexpected'; extra.mkdir()
        with self.assertRaises(ValueError): verify_package(target,plan)
        extra.rmdir(); extra.write_bytes(b'extra')
        with self.assertRaises(ValueError): verify_package(target,plan)
        extra.unlink()
        script = target/'tool.sh'; script.chmod(0o644)
        with self.assertRaises(ValueError): verify_package(target,plan)
        script.chmod(0o755)
        import os
        os.link(script,self.base/'external-link')
        with self.assertRaises(ValueError): verify_package(target,plan)

    def test_destination_symlink_and_source_directory_symlink_refused(self):
        plan = preview_package(self.snapshot,'skills/demo')
        actual = self.base/'actual'; actual.mkdir()
        symlink = self.base/'alias'; symlink.symlink_to(actual,target_is_directory=True)
        with self.assertRaises(ValueError): materialize_package(self.snapshot,plan,symlink)
        with self.assertRaises(ValueError): materialize_package(self.snapshot,plan,symlink/'target')
        target = self.base/'configured'; materialize_package(self.snapshot,plan,target)
        (target/'a/deep.bin').unlink(); (target/'a').rmdir()
        (target/'a').symlink_to(self.package/'a',target_is_directory=True)
        with self.assertRaises(ValueError): verify_package(target,plan)

    def test_export_resume_exact_subset_and_refuse_changed_or_extra_before_write(self):
        plan = preview_package(self.snapshot, 'skills/demo')
        source = self.base/'configured'
        materialize_package(self.snapshot, plan, source)
        dest = self.base/'partial'; dest.mkdir()
        (dest/'SKILL.md').write_bytes((source/'SKILL.md').read_bytes())
        inode = (dest/'SKILL.md').stat().st_ino
        copy_verified_package(source, plan, dest, resume=True)
        self.assertEqual((dest/'SKILL.md').stat().st_ino, inode)
        self.assertEqual(verify_package(dest, plan), verify_package(source, plan))
        (dest/'a.c').unlink()
        (dest/'SKILL.md').write_text('unexpected')
        with self.assertRaises(ValueError):
            copy_verified_package(source, plan, dest, resume=True)
        self.assertFalse((dest/'a.c').exists())
        (dest/'SKILL.md').write_bytes((source/'SKILL.md').read_bytes())
        (dest/'extra').write_text('not selected')
        with self.assertRaises(ValueError):
            copy_verified_package(source, plan, dest, resume=True)
        self.assertFalse((dest/'a.c').exists())

    def test_materialize_resume_reuses_verified_file_and_matching_partial_slot(self):
        from ach.review_package_source import _transfer_owner, _transfer_slot
        plan = preview_package(self.snapshot, 'skills/demo')
        target = self.base / 'persistent-stage'; target.mkdir()
        first = plan['files'][0]
        source_bytes = (self.package / first['path']).read_bytes()
        slot_dir, token = _transfer_slot(target, first)
        slot_dir.mkdir(mode=0o700)
        slot = slot_dir / token
        slot.write_bytes(source_bytes[:3]); slot.chmod(0o600)
        (slot_dir / (token + '.owner')).write_text(json.dumps(_transfer_owner(target, first, token)))
        known = plan['files'][1]
        known_path = target / known['path']
        known_path.parent.mkdir(parents=True, exist_ok=True)
        known_path.write_bytes((self.package / known['path']).read_bytes())
        inode = known_path.stat().st_ino

        inventory = materialize_package(self.snapshot, plan, target, resume=True)

        self.assertEqual(inventory, verify_package(target, plan))
        self.assertEqual(known_path.stat().st_ino, inode)
        self.assertFalse((slot_dir / token).exists())

    def test_materialize_resume_preserves_unrecognized_partial_slot(self):
        from ach.review_package_source import _transfer_owner, _transfer_slot
        plan = preview_package(self.snapshot, 'skills/demo')
        target = self.base / 'foreign-stage'; target.mkdir()
        first = plan['files'][0]
        slot_dir, token = _transfer_slot(target, first)
        slot_dir.mkdir(mode=0o700)
        slot = slot_dir / token
        slot.write_bytes(b'foreign prefix'); slot.chmod(0o600)
        (slot_dir / (token + '.owner')).write_text(json.dumps(_transfer_owner(target, first, token)))
        before = slot.read_bytes()

        with self.assertRaisesRegex(ValueError, 'partial transfer bytes differ'):
            materialize_package(self.snapshot, plan, target, resume=True)

        self.assertEqual(slot.read_bytes(), before)

    def review_library(self, accepted=True):
        from ach.review_choice_library import ReviewChoiceLibrary
        from ach.maintainer_library import HostDecision
        from ach.review_catalog import build_review_release
        from tests.test_review_catalog import minimal_catalog
        catalog = minimal_catalog()
        for item in catalog['items']:
            directory = self.repo / item['asset_id']; directory.mkdir(parents=True)
            entry = 'SKILL.md' if item['asset_id'].startswith('skills/') else 'PLAYBOOK.md'
            (directory/entry).write_text('Synthetic primary guidance.\n')
            (directory/'attachment.bin').write_bytes(b'\0\xffbinary attachment')
            script = directory/'tool.sh'; script.write_text('#!/bin/sh\nexit 93\n'); script.chmod(0o755)
        self.refresh()
        catalog['source'] = {'repository':self.repo.as_uri(),'commit':self.snapshot.commit}
        for item in catalog['items']:
            item['review_version'] = self.snapshot.commit
        manifest = build_review_release(catalog,release_id='integration',publisher='Fixture',statement='Explicit choice, no execution')
        calls = []
        service = ReviewChoiceLibrary(self.base/'review-data',consent_handler=lambda request:
            calls.append(request) or HostDecision(accepted,'fixture-event'))
        return service,manifest,calls

    def test_library_issue_choice_full_copy_separate_export_repeat_and_withdraw(self):
        from ach.maintainer_results import digest
        service,manifest,calls = self.review_library()
        result = next(r for r in manifest['results'] if r['review']['primary_conclusion'] == 'specific_issues')
        ident = result['id']; kind = result['type']; name = ident.split('/')[1]
        job = service.choose(manifest,expected_digest=digest(manifest),selected_ids=[ident])['job_id']
        state = service.resume(job,local_repository=str(self.repo))
        self.assertEqual(state['admitted'],1)
        value = service.read(name,kind)
        self.assertEqual(value['retained_file_count'],3)
        self.assertEqual(value['readable_file_count'],1)
        self.assertFalse(value['execution_authorized'])
        dest = self.base/'host-copy'
        self.assertFalse(dest.exists())
        first = service.export(job,selected_ids=[ident],destination=str(dest))
        self.assertTrue(first['exported'], first)
        self.assertEqual((dest/ident/'attachment.bin').read_bytes(), b'\0\xffbinary attachment')
        inode = (dest/ident/'tool.sh').stat().st_ino
        again = service.export(job,selected_ids=[ident],destination=str(dest))
        self.assertTrue(again['exported'], again)
        self.assertEqual((dest/ident/'tool.sh').stat().st_ino,inode)
        self.assertEqual(calls[-1]['operation'],'export_review_choice')
        self.assertTrue(service.withdraw(job)['withdrawn'])
        with self.assertRaises(ValueError): service.read(name,kind)
        with self.assertRaises(ValueError): service.export(job,selected_ids=[ident],destination=str(dest))
        self.assertTrue((dest/ident/'attachment.bin').exists())

    def test_library_declined_choice_never_copies(self):
        from ach.maintainer_results import digest
        service,manifest,calls = self.review_library(accepted=False)
        ident = manifest['results'][0]['id']
        job = service.choose(manifest,expected_digest=digest(manifest),selected_ids=[ident])['job_id']
        self.assertEqual(service.resume(job,local_repository=str(self.repo))['admitted'],0)
        self.assertFalse(service._entry(ident).exists())

    def test_git_submodule_is_refused_during_complete_preflight(self):
        git(self.repo, 'update-index', '--add', '--cacheinfo',
            '160000,' + self.snapshot.commit + ',skills/demo/vendor')
        git(self.repo, '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
            'commit', '-m', 'Synthetic gitlink only; never initialize submodule')
        snapshot = LocalGitSnapshot(self.base/'submodule-cache', git(self.repo,'rev-parse','HEAD'))
        snapshot.acquire(self.repo)
        with self.assertRaisesRegex(ValueError, 'submodules'):
            preview_package(snapshot, 'skills/demo')

    def test_export_recovers_interrupted_private_slot_before_publication(self):
        from ach.review_package_source import _transfer_slot
        plan = preview_package(self.snapshot,'skills/demo')
        source = self.base/'configured'; materialize_package(self.snapshot,plan,source)
        target = self.base/'partial'; target.mkdir()
        f = plan['files'][0]
        slots,token = _transfer_slot(target,f); slots.mkdir()
        (slots/token).write_bytes(b'partial interrupted stream')
        (slots/'foreign-file').write_text('must remain')
        copy_verified_package(source,plan,target,resume=True)
        self.assertEqual(verify_package(target,plan),verify_package(source,plan))
        self.assertFalse((slots/token).exists())
        self.assertEqual((slots/'foreign-file').read_text(),'must remain')

    def test_export_recovers_linked_slot_after_publication_without_overwriting(self):
        import os
        from ach.review_package_source import _transfer_slot
        plan = preview_package(self.snapshot,'skills/demo')
        source = self.base/'configured'; materialize_package(self.snapshot,plan,source)
        target = self.base/'partial'; target.mkdir()
        f = plan['files'][0]
        slots,token = _transfer_slot(target,f); slots.mkdir()
        (slots/token).write_bytes((source/f['path']).read_bytes())
        (slots/token).chmod(0o755 if f['mode']=='100755' else 0o644)
        (target/f['path']).parent.mkdir(parents=True,exist_ok=True)
        os.link(slots/token,target/f['path'])
        inode = (target/f['path']).stat().st_ino
        self.assertEqual((target/f['path']).stat().st_nlink,2)
        copy_verified_package(source,plan,target,resume=True)
        self.assertEqual((target/f['path']).stat().st_ino,inode)
        self.assertEqual((target/f['path']).stat().st_nlink,1)
        self.assertFalse(slots.exists())
        self.assertEqual(verify_package(target,plan),verify_package(source,plan))

    def test_library_nondefault_limits_restart_uses_receipt_limits(self):
        from ach.maintainer_results import digest
        from ach.review_choice_library import ReviewChoiceLibrary
        service,manifest,_ = self.review_library()
        service.package_limits = {'max_files':7,'max_package_bytes':12345,'max_file_bytes':1234}
        result = manifest['results'][0]; ident = result['id']
        job = service.choose(manifest,expected_digest=digest(manifest),selected_ids=[ident])['job_id']
        self.assertEqual(service.resume(job,local_repository=str(self.repo))['admitted'],1)
        restarted = ReviewChoiceLibrary(service.root)
        self.assertEqual(restarted.status(job)['admitted'],1)
        self.assertEqual(restarted.read(ident.split('/')[1],result['type'])['retained_file_count'],3)

    def test_library_withdraw_during_export_confirmation_refuses_stale_write(self):
        from ach.maintainer_results import digest
        from ach.review_choice_library import ReviewChoiceLibrary
        from ach.maintainer_library import HostDecision
        service,manifest,_ = self.review_library()
        ident = manifest['results'][0]['id']
        job = service.choose(manifest,expected_digest=digest(manifest),selected_ids=[ident])['job_id']
        service.resume(job,local_repository=str(self.repo))
        other = ReviewChoiceLibrary(service.root,consent_handler=lambda request:HostDecision(True,'withdraw'))
        def confirm(request):
            other.withdraw(job)
            return HostDecision(True,'now-stale-export')
        service.consent_handler = confirm
        dest = self.base/'never-write'
        with self.assertRaises(ValueError):
            service.export(job,selected_ids=[ident],destination=str(dest))
        self.assertFalse(dest.exists())
        self.assertEqual(other.status(job)['admitted'],0)

    def test_library_foreign_partial_and_declined_export_never_overwrite(self):
        from ach.maintainer_results import digest
        from ach.maintainer_library import HostDecision
        service,manifest,_ = self.review_library()
        ident = manifest['results'][0]['id']
        job = service.choose(manifest,expected_digest=digest(manifest),selected_ids=[ident])['job_id']
        service.resume(job,local_repository=str(self.repo))
        dest = self.base/'foreign'; (dest/ident).mkdir(parents=True)
        existing = dest/ident/'attachment.bin'; existing.write_bytes(b'foreign bytes')
        result = service.export(job,selected_ids=[ident],destination=str(dest))
        self.assertFalse(result['exported'])
        self.assertEqual(existing.read_bytes(),b'foreign bytes')
        self.assertEqual(list((dest/ident).iterdir()),[existing])
        service.consent_handler = lambda request:HostDecision(False,'declined-export')
        denied = self.base/'denied'
        result = service.export(job,selected_ids=[ident],destination=str(denied))
        self.assertFalse(result['exported'])
        self.assertFalse(denied.exists())
