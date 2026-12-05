"""Pure synthetic review-choice contracts; no upstream source or network.

The installed packaged catalog test verifies metadata only, not a repeated
semantic review. No fixture script is executed and no package is installed.
"""
import copy
import json
from importlib.resources import files
import unittest

from ach.review_catalog import (SCHEMA, CONCLUSIONS, build_review_release,
                                is_review_choice, summary, validate, validate_catalog)
from ach.maintainer_results import digest, select_release, validate_release, validate_result

COMMIT = '1' * 40


def minimal_catalog():
    """All four conclusions are equally selectable; no historical categories."""
    labels = {'no_clear_issue': '未发现明确问题', 'use_notes_only': '使用说明',
              'specific_issues': '具体问题', 'uncertain': '不确定'}
    items = []
    for i, conclusion in enumerate(CONCLUSIONS):
        items.append({'asset_id': ('experts/' if i % 2 else 'skills/') + 'fixture-' + str(i),
                      'review_recorded': True, 'primary_conclusion': conclusion,
                      'primary_label': labels[conclusion], 'tags': ['normal_use_note'],
                      'remark': 'Original fixture assessment: ' + conclusion,
                      'existing_findings': [{'source_field': 'details.findings[0]',
                                             'original_category': 'findings',
                                             'text': 'Synthetic content note, not a safety approval.'}],
                      'necessary_limits': [], 'material_gaps': [],
                      'classification_evidence_fields': ['details.findings[0]'],
                      'review_version': COMMIT})
    return {'schema': 'ach.review-reference-catalog/1', 'purpose': 'Synthetic review choices',
            'source': {'repository': 'https://example.invalid/fixture', 'commit': COMMIT},
            'review_method': 'Existing static analysis', 'classification_method': 'Manual semantic classification',
            'total_assets': 4, 'review_recorded_count': 4,
            'primary_counts': {c: 1 for c in CONCLUSIONS}, 'primary_labels': labels,
            'first_setup_groups': {'no_explicit_issue_including_use_notes': 2,
                                   'with_specific_remarks': 1, 'uncertain_included_content': 1},
            'overlapping_tag_counts': {'normal_use_note': 4}, 'tag_count_note': 'Tags overlap',
            'selection_policy': {'all_categories_user_selectable': True, 'automatic_blocking': False,
                                 'automatic_installation': False, 'grants_execution_permissions': False},
            'items': items}


def minimal_review_release():
    return build_review_release(minimal_catalog(), release_id='synthetic-choice', publisher='Fixture maintainer',
                                statement='Read notes and choose; no execution permission.')


class ReviewCatalogTests(unittest.TestCase):
    def assert_rejected(self, mutate):
        manifest = minimal_review_release()
        mutate(manifest)
        with self.assertRaises(ValueError):
            validate_release(manifest)

    def test_complete_catalog_is_preserved_and_copied(self):
        catalog = minimal_catalog()
        manifest = build_review_release(catalog, release_id='one', publisher='Fixture', statement='Explicit choice')
        self.assertEqual(manifest['catalog'], catalog)
        catalog['items'][0]['remark'] = 'Changed caller data'
        self.assertNotEqual(manifest['catalog'], catalog)
        self.assertTrue(is_review_choice(manifest))
        self.assertIs(validate_release(manifest), manifest)
        self.assertEqual(manifest['exceptions'], [])
        self.assertTrue(all(r['scope'] == 'complete_package' for r in manifest['results']))

    def test_all_conclusions_can_be_selected_without_execution_authority(self):
        manifest = minimal_review_release()
        ids = [i['id'] for i in manifest['results']]
        receipt = select_release(manifest, expected_digest=digest(manifest), selected_ids=ids, accepted=True)
        self.assertEqual(receipt['selected_ids'], sorted(ids))
        self.assertFalse(receipt['action_permissions_granted'])
        self.assertFalse(receipt['persists_or_enables_content'])
        denied = select_release(manifest, expected_digest=digest(manifest), selected_ids=ids, accepted=False)
        self.assertFalse(denied['accepted'])
        with self.assertRaises(ValueError):
            select_release(manifest, expected_digest='0' * 64, selected_ids=ids, accepted=True)

    def test_empty_remark_rejected(self):
        self.assert_rejected(lambda m: m['catalog']['items'][0].update(remark=''))

    def test_empty_conclusion_not_pass(self):
        self.assert_rejected(lambda m: m['catalog']['items'][0].update(primary_conclusion=''))

    def test_primary_count_mismatch(self):
        self.assert_rejected(lambda m: m['catalog']['primary_counts'].update(use_notes_only=2))

    def test_review_must_match_catalog(self):
        self.assert_rejected(lambda m: m['results'][0]['review'].update(remark='different'))

    def test_source_commit_must_match_catalog(self):
        self.assert_rejected(lambda m: m['results'][0]['source'].update(commit='a' * 40))

    def test_duplicate_result_rejected(self):
        self.assert_rejected(lambda m: m['results'].__setitem__(1, copy.deepcopy(m['results'][0])))

    def test_narrow_scope_rejected(self):
        self.assert_rejected(lambda m: m['results'][0].update(scope='primary_guidance_entry'))

    def test_historical_exclusion_rejected(self):
        self.assert_rejected(lambda m: m['exceptions'].append({'id': 'skills/old', 'category': 'hold'}))

    def test_invalid_optional_tree_rejected(self):
        self.assert_rejected(lambda m: m['results'][0]['source'].update(tree_oid=''))

    def test_unrecorded_review_rejected(self):
        self.assert_rejected(lambda m: m['catalog']['items'][0].update(review_recorded=False))

    def test_boolean_is_not_count(self):
        self.assert_rejected(lambda m: m['catalog']['primary_counts'].update(uncertain=True))

    def test_optional_tree_map_requires_exact_assets(self):
        c = minimal_catalog()
        trees = {i['asset_id']: '2' * 40 for i in c['items']}
        m = build_review_release(c, release_id='trees', publisher='Fixture', statement='Explicit', tree_oids=trees)
        self.assertTrue(all(r['source']['tree_oid'] == '2' * 40 for r in m['results']))
        trees.pop(next(iter(trees)))
        with self.assertRaises(ValueError):
            build_review_release(c, release_id='trees', publisher='Fixture', statement='Explicit', tree_oids=trees)

    def test_catalog_counts_tags_and_groups_are_derived(self):
        for key in ('total_assets', 'review_recorded_count'):
            with self.subTest(key=key):
                self.assert_rejected(lambda m: m['catalog'].update({key: 5}))
        self.assert_rejected(lambda m: m['catalog']['first_setup_groups'].update(with_specific_remarks=0))
        self.assert_rejected(lambda m: m['catalog']['overlapping_tag_counts'].update(normal_use_note=3))
        s = summary(minimal_review_release())
        self.assertEqual(s['first_setup_groups']['no_explicit_issue_including_use_notes'], 2)
        self.assertEqual(s['selectable_count'], 4)
        self.assertFalse(s['runtime_certified'])
        self.assertIn('not security vulnerability counts', s['counts_meaning'])

    def test_no_automatic_permission_or_blank_evidence(self):
        self.assert_rejected(lambda m: m['catalog']['selection_policy'].update(grants_execution_permissions=True))
        self.assert_rejected(lambda m: m['catalog']['items'][0].update(classification_evidence_fields=[]))
        self.assert_rejected(lambda m: m['catalog']['items'][0]['existing_findings'][0].update(text=''))

    def test_legacy_validators_not_relaxed(self):
        # A new result may not masquerade as a historical bound projection.
        with self.assertRaises(ValueError):
            validate_result(minimal_review_release()['results'][0])
        for schema in ('ach.maintainer-results/1', 'ach.maintainer-declaration/1', 'ach.review-choice/2'):
            m = minimal_review_release()
            m['schema'] = schema
            with self.subTest(schema=schema), self.assertRaises(ValueError):
                validate_release(m)

    def test_packaged_catalog(self):
        catalog = json.loads(files('ach').joinpath('resources', 'review-catalog.json').read_text(encoding='utf-8'))
        validate_catalog(catalog)
        m = build_review_release(catalog, release_id='packaged-catalog', publisher='Fixture maintainer',
                                 statement='Metadata consistency test, not runtime certification')
        self.assertEqual(summary(m)['total_assets'], 724)
        self.assertEqual(summary(m)['first_setup_groups'], {
            'no_explicit_issue_including_use_notes': 109, 'with_specific_remarks': 614,
            'uncertain_included_content': 1})
        self.assertEqual({i['id'] for i in m['results']}, {i['asset_id'] for i in catalog['items']})


if __name__ == '__main__':
    unittest.main()
