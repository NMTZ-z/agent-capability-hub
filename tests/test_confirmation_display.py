"""ACH confirmation presentation remains bounded without weakening its binding."""
import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from ach.maintainer_results import digest
from ach.release_session import ReleaseSession
from tests.test_release_session import Host


class ConfirmationDisplayTests(unittest.TestCase):
    def test_full_builtin_choice_uses_bounded_summary_and_exact_selection(self):
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            root = Path(temporary) / 'fresh'
            product = ReleaseSession(root)
            host = Host(action='decline')
            manifest_digest = digest(product.builtin)
            preview = product.preview(host, manifest_digest)
            outcome = asyncio.run(product.confirm(host, preview['preview_id']))
            self.assertFalse(outcome['changed'])
            self.assertFalse(root.exists())
            self.assertEqual(len(host.calls), 1)
            message, schema = host.calls[0]
            self.assertLessEqual(len(message.encode()), 16384)
            display = json.loads(message.split('\n', 1)[1])
            self.assertEqual(display['selection_scope'], 'all')
            self.assertEqual(display['selected_count'], 724)
            self.assertEqual(display['selection_digest'], preview['selection_digest'])
            self.assertEqual(display['manifest_digest'], manifest_digest)
            self.assertEqual(display['source'], product.builtin['source'])
            self.assertEqual(display['review_summary'], preview['review_summary'])
            self.assertEqual(display['details_call'], {'tool': 'get_maintainer_release_items',
                'arguments': {'release_digest': manifest_digest, 'offset': 0, 'limit': 25}})
            self.assertEqual(schema['required'], ['confirm', 'choice_binding'])
            self.assertEqual(schema['properties']['confirm']['default'], False)

    def test_compact_display_keeps_the_full_choice_bound_at_commit(self):
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            product = ReleaseSession(Path(temporary) / 'fresh')
            host = Host()
            preview = product.preview(host, digest(product.builtin))
            result = asyncio.run(product.confirm(host, preview['preview_id']))
            self.assertEqual(result['status'], 'choice_recorded')
            self.assertEqual(result['outcome']['status']['selected_total'], 724)
            self.assertFalse(result['human_identity_verified'])
            self.assertEqual(result['outcome']['status']['package_configured'], 0)
            self.assertEqual(result['outcome']['status']['admitted'], 0)

    def test_compact_display_does_not_accept_a_different_binding_or_replay(self):
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            root = Path(temporary) / 'fresh'
            product = ReleaseSession(root)
            host = Host()
            host.reply = {'action': 'accept', 'content': {'confirm': True, 'choice_binding': 'wrong'}}
            preview = product.preview(host, digest(product.builtin))
            result = asyncio.run(product.confirm(host, preview['preview_id']))
            self.assertEqual(result['status'], 'confirmation_binding_mismatch')
            self.assertFalse(result['changed'])
            self.assertFalse(root.exists())
            with self.assertRaisesRegex(ValueError, 'consumed'):
                asyncio.run(product.confirm(host, preview['preview_id']))

    def test_partial_selection_keeps_its_exact_items_and_review_notes(self):
        with tempfile.TemporaryDirectory(dir='/private/tmp') as temporary:
            product = ReleaseSession(Path(temporary) / 'fresh')
            host = Host(action='decline')
            selected = sorted(row['id'] for row in product.builtin['results'])[:3]
            preview = product.preview(host, digest(product.builtin), scope='selected', selected_ids=selected)
            result = asyncio.run(product.confirm(host, preview['preview_id']))
            self.assertFalse(result['changed'])
            display = json.loads(host.calls[0][0].split('\n', 1)[1])
            self.assertEqual(display['selected_ids'], selected)
            self.assertNotIn('selection_scope', display)
            self.assertEqual({row['id'] for row in display['selected_review_remarks']}, set(selected))


if __name__ == '__main__':
    unittest.main()
