"""First-use choices via public session/CLI APIs; confirmations are synthetic."""
import asyncio
import contextlib
import io
import json
import os
import shlex
from unittest.mock import patch
from pathlib import Path
import tempfile
import unittest
from ach.cli import main
from ach.release_session import ReleaseSession
from ach.review_choice_library import ReviewChoiceLibrary
from tests.test_release_session import Host


class FirstRunChoiceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve() / 'data'
        self.product = ReleaseSession(self.root)
        self.host = Host()

    def decide(self, choice, **options):
        p = self.product.preview_first_run(self.host, choice, **options)
        return asyncio.run(self.product.confirm(self.host, p['preview_id']))

    def test_all_creates_one_fixed_full_target_without_fetching(self):
        result = self.decide('all')
        message, _ = self.host.calls[0]
        self.assertIn('「全部启用」', message.partition('\n')[0])
        self.assertIn('创建下载任务', message)
        self.assertIn('724 项 WorkBuddy 能力', message)
        self.assertIn('只授权下载和接入', message)
        for detail in ('429', '295', '109', '614', '1 项', '静态', '不保证运行',
                       self.product.builtin['source']['repository'], self.product.builtin['source']['commit']):
            self.assertIn(detail, message)
        self.assertLess(len(message), 500)
        self.assertNotIn('{', message)
        self.assertEqual(result['first_run']['decision'], 'all')
        self.assertEqual(result['first_run']['next_tool'], 'get_maintainer_acquisition_progress')
        status = ReviewChoiceLibrary(self.root).status(result['first_run']['job_id'])
        self.assertEqual(status['selected_total'], 724)
        self.assertEqual(status['package_configured'], 0)
        self.assertEqual(len(status['items']), 724)
        self.assertFalse(result['execution_authorized'])
        again = ReleaseSession(self.root).preview_first_run(Host(), 'all')
        self.assertEqual(again['status'], 'already_decided')
        self.assertNotIn('summary', again['first_run'])
        self.assertEqual(len(self.host.calls), 1)
        self.assertFalse((self.root / '.review-choice-library/sources').exists())

    def test_cancel_and_missing_confirmation_leave_choice_undecided(self):
        for action, support, expected in [('cancel', True, 'confirmation_cancel'),
                                          ('decline', True, 'confirmation_decline'),
                                          ('accept', False, 'confirmation_unavailable')]:
            with self.subTest(action=action, support=support):
                self.host = Host(action=action, support=support)
                self.assertEqual(self.decide('skip')['status'], expected)
                self.assertEqual(self.product.first_run_status()['decision'], 'undecided')
                self.assertFalse((self.root / '.review-choice-library').exists())

    def test_no_form_provides_complete_operator_commands_without_recording_choice(self):
        host = Host(support=False)
        preview = self.product.preview_first_run(host)
        instructions = preview['host']['next_step']
        self.assertIn('操作员本人', instructions)
        self.assertIn('不得代执行', instructions)
        for choice in ('all', 'skip'):
            command = next(line.split('：', 1)[1] for line in instructions.splitlines()
                           if '--choice ' + choice + ' --confirm' in line)
            args = shlex.split(command)
            self.assertEqual(args[args.index('--root') + 1], str(self.root))
            self.assertEqual('--fetch-remote' in args, choice == 'all')
        self.assertEqual(self.product.first_run_status()['decision'], 'undecided')
        self.assertFalse(self.root.exists())

    def test_operator_remedy_supports_explicit_revisit_after_skip(self):
        self.decide('skip')
        host = Host(support=False)
        preview = self.product.preview_first_run(host, 'all', revisit=True)
        command = next(line.split('：', 1)[1] for line in preview['host']['next_step'].splitlines()
                       if line.startswith('全部启用：'))
        args = shlex.split(command)
        self.assertIn('--revisit', args)
        unavailable = asyncio.run(self.product.confirm(host, preview['preview_id']))
        self.assertIn('--revisit', unavailable['host']['next_step'])
        output = io.StringIO()
        status = {'acquisition_progress': {}, 'acquisition_counts': {'success': 723, 'restricted': 1},
                  'package_configured': 723, 'guide_available': 723}
        with contextlib.redirect_stdout(output), patch('ach.release_session.ReviewChoiceLibrary.resume',
                                                       return_value=status) as acquire:
            self.assertEqual(main(args[3:]), 0)
        value = json.loads(output.getvalue())
        self.assertEqual(value['first_run']['decision'], 'all')
        acquire.assert_called_once_with(value['first_run']['job_id'], fetch_remote=True)
        self.assertEqual(value['acquisition']['guide_available'], 723)

    def test_skip_requires_explicit_revisit_to_request_all(self):
        self.decide('skip')
        message, _ = self.host.calls[0]
        self.assertIn('「跳过」', message.partition('\n')[0])
        self.assertIn('记住跳过 WorkBuddy 下载', message)
        self.assertIn('主动开启下载', message)
        self.assertLess(len(message), 500)
        self.assertNotIn('{', message)
        self.assertEqual(self.product.preview_first_run(self.host, 'all')['status'], 'already_decided')
        self.assertEqual(self.decide('all', revisit=True)['first_run']['decision'], 'all')
        self.assertEqual(len(self.host.calls), 2)

    def test_single_choice_defaults_to_cancel_and_rejects_a_previous_form(self):
        self.host.action = 'cancel'
        self.assertEqual(self.decide('skip')['status'], 'confirmation_cancel')
        message, schema = self.host.calls[0]
        self.assertEqual(list(schema['properties']), ['confirm'])
        self.assertEqual(schema['required'], ['confirm'])
        field = schema['properties']['confirm']
        self.assertEqual([option['title'] for option in field['oneOf']], ['取消', '确认跳过'])
        cancel, approve = (option['const'] for option in field['oneOf'])
        self.assertEqual(field['default'], cancel)
        self.assertNotIn(approve, message)

        self.host.reply = {'action': 'accept', 'content': {'confirm': approve}}
        self.assertEqual(self.decide(None)['status'], 'confirmation_binding_mismatch')
        field = self.host.calls[1][1]['properties']['confirm']
        options = {option['title']: option['const'] for option in field['oneOf']}
        self.assertEqual(list(options), ['稍后再选', '全部启用', '跳过'])
        self.assertEqual(field['default'], options['稍后再选'])
        self.assertNotEqual(options['全部启用'], options['跳过'])

        self.host.reply = {'action': 'accept', 'content': {'confirm': 'all'}}
        self.assertEqual(self.decide(None)['status'], 'confirmation_binding_mismatch')
        self.host.reply = {'action': 'accept', 'content': {'confirm': options['稍后再选']}}
        self.assertEqual(self.decide(None)['status'], 'confirmation_cancel')
        self.assertEqual(self.product.first_run_status()['decision'], 'undecided')
        self.assertFalse((self.root / '.review-choice-library').exists())

    def test_two_sessions_cannot_overwrite_a_recorded_choice(self):
        other = ReleaseSession(self.root)
        second_host = Host()
        stale = other.preview_first_run(second_host, 'all')
        self.decide('skip')
        result = asyncio.run(other.confirm(second_host, stale['preview_id']))
        self.assertEqual(result['status'], 'already_decided')
        self.assertEqual(second_host.calls, [])
        self.assertEqual(other.first_run_status()['decision'], 'skip')

    def test_concurrent_confirmation_does_not_prompt_twice(self):
        other = ReleaseSession(self.root)
        second_host = Host()
        async def concurrent():
            entered, release = asyncio.Event(), asyncio.Event()
            base = self.host.elicit_form
            async def slow(**kwargs):
                entered.set()
                await release.wait()
                return await base(**kwargs)
            self.host.elicit_form = slow
            first = self.product.preview_first_run(self.host, 'skip')
            second = other.preview_first_run(second_host, 'all')
            first_task = asyncio.create_task(self.product.confirm(self.host, first['preview_id']))
            await asyncio.wait_for(entered.wait(), 2)
            try:
                result = await other.confirm(second_host, second['preview_id'])
                self.assertEqual(result['status'], 'confirmation_in_progress')
                self.assertEqual(second_host.calls, [])
            finally:
                release.set()
            self.assertEqual((await first_task)['first_run']['decision'], 'skip')
        asyncio.run(concurrent())

    def test_operator_cli_requires_explicit_confirmation_and_is_idempotent(self):
        def invoke(*extra):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main(['--root', str(self.root), 'first-run-choice', '--choice', 'skip', *extra])
            return code, json.loads(output.getvalue())
        code, result = invoke()
        self.assertEqual(code, 1)
        self.assertEqual(result['status'], 'confirmation_required')
        self.assertFalse(self.root.exists())
        code, result = invoke('--confirm')
        self.assertEqual((code, result['first_run']['decision']), (0, 'skip'))
        self.assertFalse(result['human_identity_verified'])
        self.assertEqual(invoke('--confirm')[1]['status'], 'already_decided')

    def test_committed_all_choice_survives_interrupted_first_run_receipt(self):
        original_replace = os.replace
        def interrupt(source, destination, *args, **kwargs):
            if Path(destination).name == '.ach-first-run.json':
                raise OSError('simulated interruption after trust commit')
            return original_replace(source, destination, *args, **kwargs)
        with patch('os.replace', side_effect=interrupt), self.assertRaises(OSError):
            self.decide('all')
        restarted = ReleaseSession(self.root)
        status = restarted.first_run_status()
        self.assertEqual(status['decision'], 'all')
        self.assertFalse(status['introduction_required'])
        self.assertEqual(restarted.preview_first_run(Host(), 'all')['status'], 'already_decided')
        self.assertEqual(ReviewChoiceLibrary(self.root).status(status['job_id'])['selected_total'], 724)

    def test_invalid_or_linked_choice_is_preserved_and_rejected(self):
        self.decide('skip')
        path = self.root / '.ach-first-run.json'
        path.write_text('{"schema":"unknown"}')
        with self.assertRaises(ValueError):
            self.product.first_run_status()
        self.assertEqual(path.read_text(), '{"schema":"unknown"}')
        outside = self.root.parent / 'outside'
        outside.write_text('preserve')
        path.unlink()
        path.symlink_to(outside)
        with self.assertRaises(ValueError):
            self.product.first_run_status()
        self.assertEqual(outside.read_text(), 'preserve')

    def test_skip_to_all_receipt_interruption_recovers_the_new_choice(self):
        self.decide('skip')
        original_replace = os.replace
        def interrupt(source, destination, *args, **kwargs):
            if Path(destination).name == '.ach-first-run.json':
                raise OSError('simulated failure after revisited all confirmation')
            return original_replace(source, destination, *args, **kwargs)
        with patch('os.replace', side_effect=interrupt), self.assertRaises(OSError):
            self.decide('all', revisit=True)
        restarted = ReleaseSession(self.root)
        self.assertEqual(restarted.first_run_status()['decision'], 'all')
        self.assertEqual(restarted.preview_first_run(Host(), 'all')['status'], 'already_decided')
        self.assertEqual(len(self.host.calls), 2)

    def test_custom_release_without_confirmation_keeps_its_own_remedy(self):
        from tests.test_review_catalog import minimal_review_release
        manifest = minimal_review_release()
        path = self.root.parent / 'custom.json'
        path.write_text(json.dumps(manifest))
        product, host = ReleaseSession(self.root, [path]), Host(support=False)
        key = product.list_releases()['releases'][0]['manifest_digest']
        p = product.preview(host, key)
        result = asyncio.run(product.confirm(host, p['preview_id']))
        self.assertEqual(result['status'], 'confirmation_unavailable')
        self.assertNotIn('first-run-choice', result['host']['next_step'])
        self.assertEqual(product.first_run_status()['decision'], 'custom_releases')
