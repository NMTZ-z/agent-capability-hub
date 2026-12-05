"""Informational review choices over complete, fixed-source packages.

This is a separate contract, not a relaxation of historical bound projections.
A recorded review, including a specific issue or uncertainty, may be selected by
its user. Selection never runs code or grants account/network permissions. The
acquisition layer must resolve the package tree from the fixed commit and verify
actual bytes; this pure module does not certify a caller-supplied tree identity.
"""
from __future__ import annotations

import copy
import json
from importlib.resources import files
from collections import Counter

SCHEMA = 'ach.review-choice/1'
CATALOG_SCHEMA = 'ach.review-reference-catalog/1'
METHOD_VERSION = 'ach.review-choice-method/1'
CONCLUSIONS = ('no_clear_issue', 'use_notes_only', 'specific_issues', 'uncertain')
_POLICY = {'all_categories_user_selectable': True, 'automatic_blocking': False,
           'automatic_installation': False, 'grants_execution_permissions': False}


def is_review_choice(value):
    return isinstance(value, dict) and value.get('schema') == SCHEMA


def _helpers():
    # Deferred to keep maintainer_results dispatch free from an import cycle.
    from .maintainer_results import _require, _hash, _text, _identity, digest, standard_identity
    return _require, _hash, _text, _identity, digest, standard_identity


def _counts(items):
    counts = Counter(i['primary_conclusion'] for i in items)
    return {k: counts[k] for k in CONCLUSIONS}


def _groups(counts):
    return {'no_explicit_issue_including_use_notes': counts['no_clear_issue'] + counts['use_notes_only'],
            'with_specific_remarks': counts['specific_issues'],
            'uncertain_included_content': counts['uncertain']}


def validate_catalog(catalog):
    require, hash_, text, identity, _, _ = _helpers()
    require(isinstance(catalog, dict) and set(catalog) == {
        'schema', 'purpose', 'source', 'review_method', 'classification_method', 'total_assets',
        'review_recorded_count', 'primary_counts', 'primary_labels', 'first_setup_groups',
        'overlapping_tag_counts', 'tag_count_note', 'selection_policy', 'items'},
        'exact review catalog fields required')
    require(catalog['schema'] == CATALOG_SCHEMA, 'unsupported review catalog schema')
    for key in ('purpose', 'review_method', 'classification_method', 'tag_count_note'):
        require(text(catalog[key]), 'nonempty catalog explanation required: ' + key)
    source = catalog['source']
    require(isinstance(source, dict) and set(source) == {'repository', 'commit'}
            and text(source['repository']) and hash_(source['commit'], 40), 'fixed catalog source required')
    policy = catalog['selection_policy']
    require(isinstance(policy, dict) and set(policy) == set(_POLICY)
            and all(type(policy[k]) is bool and policy[k] is v for k, v in _POLICY.items()),
            'catalog permits user choice, not automatic blocking/install/execution')
    labels = catalog['primary_labels']
    require(isinstance(labels, dict) and set(labels) == set(CONCLUSIONS)
            and all(text(v) for v in labels.values()), 'explicit conclusion labels required')
    items = catalog['items']
    require(isinstance(items, list) and bool(items), 'nonempty complete catalog required')
    seen, tags = set(), Counter()
    for item in items:
        require(isinstance(item, dict) and set(item) == {
            'asset_id', 'review_recorded', 'primary_conclusion', 'primary_label', 'tags', 'remark',
            'existing_findings', 'necessary_limits', 'material_gaps', 'classification_evidence_fields',
            'review_version'}, 'exact reviewed asset fields required')
        asset = item['asset_id']
        identity(asset)
        require(asset not in seen, 'duplicate catalog asset')
        seen.add(asset)
        require(item['review_recorded'] is True, 'unrecorded review cannot become a pass')
        conclusion = item['primary_conclusion']
        require(isinstance(conclusion, str) and conclusion in CONCLUSIONS,
                'explicit primary conclusion required; blank is not a pass')
        require(item['primary_label'] == labels[conclusion] and text(item['remark']),
                'matching label and nonempty per-asset remark required')
        require(item['review_version'] == source['commit'], 'mixed catalog review versions')
        item_tags = item['tags']
        require(isinstance(item_tags, list) and all(text(t) for t in item_tags)
                and len(set(item_tags)) == len(item_tags), 'nonduplicate text tags required')
        tags.update(item_tags)
        for field in ('existing_findings', 'necessary_limits', 'material_gaps'):
            require(isinstance(item[field], list), 'review notes must be lists')
            for note in item[field]:
                require(isinstance(note, dict) and set(note) == {'source_field', 'original_category', 'text'}
                        and all(text(v) for v in note.values()), 'preserved review note fields required')
        fields = item['classification_evidence_fields']
        require(isinstance(fields, list) and bool(fields) and all(text(f) for f in fields),
                'explicit existing-record field references required')
    for field in ('total_assets', 'review_recorded_count'):
        require(type(catalog[field]) is int and catalog[field] == len(items), 'catalog count mismatch: ' + field)
    counts = _counts(items)
    for field, expected in (('primary_counts', counts), ('first_setup_groups', _groups(counts)),
                            ('overlapping_tag_counts', dict(tags))):
        actual = catalog[field]
        require(isinstance(actual, dict) and set(actual) == set(expected)
                and all(type(v) is int for v in actual.values()) and actual == expected,
                'derived catalog count mismatch: ' + field)
    return catalog


def _method(catalog):
    *_, digest, _ = _helpers()
    return {'version': METHOD_VERSION, 'digest': digest({
        'review_method': catalog['review_method'],
        'classification_method': catalog['classification_method']})}


def validate(manifest):
    require, hash_, text, identity, _, standard_identity = _helpers()
    require(is_review_choice(manifest) and set(manifest) == {
        'schema', 'release_id', 'publisher', 'statement', 'method', 'source', 'standard',
        'results', 'exceptions', 'catalog'}, 'exact review-choice release fields required')
    for field in ('release_id', 'publisher', 'statement'):
        require(text(manifest[field]), 'explicit publisher and user-choice statement required')
    catalog = validate_catalog(manifest['catalog'])
    require(manifest['source'] == catalog['source'], 'release and catalog source differ')
    require(manifest['method'] == _method(catalog), 'review method identity mismatch')
    require(manifest['standard'] == standard_identity(), 'review-choice standard mismatch')
    require(isinstance(manifest['exceptions'], list) and not manifest['exceptions'],
            'review choices do not inherit historical category exclusions')
    results = manifest['results']
    require(isinstance(results, list) and len(results) == len(catalog['items']), 'all catalog assets must be selectable')
    by_id = {i['asset_id']: i for i in catalog['items']}
    seen = set()
    for result in results:
        require(isinstance(result, dict) and set(result) == {'id', 'type', 'source', 'review', 'scope'},
                'exact review-choice result fields required')
        asset = result['id']
        require(identity(asset) == result['type'] and asset in by_id and asset not in seen,
                'result must identify one matching catalog asset')
        seen.add(asset)
        source = result['source']
        require(isinstance(source, dict) and set(source) in ({'commit'}, {'commit', 'tree_oid'})
                and source['commit'] == catalog['source']['commit'], 'fixed result source required')
        if 'tree_oid' in source:
            require(hash_(source['tree_oid'], 40), 'invalid optional package tree')
        reviewed = by_id[asset]
        require(result['review'] == {'primary_conclusion': reviewed['primary_conclusion'],
                                     'remark': reviewed['remark']}, 'result review differs from catalog')
        require(result['scope'] == 'complete_package', 'review-choice scope is the complete package')
    require(seen == set(by_id), 'catalog/result asset sets differ')
    return manifest


def build_review_release(catalog, *, release_id, publisher, statement, tree_oids=None):
    """Build a pure manifest; tree_oids, if supplied, is an exact full ID map.

    Omitting trees does not waive integrity: acquisition must resolve each ID
    from source.commit and verify the obtained tree before making content usable.
    """
    require, hash_, _, identity, _, standard_identity = _helpers()
    validate_catalog(catalog)
    ids = {i['asset_id'] for i in catalog['items']}
    if tree_oids is not None:
        require(isinstance(tree_oids, dict) and set(tree_oids) == ids
                and all(hash_(v, 40) for v in tree_oids.values()), 'exact fixed tree map required')
    results = []
    for item in catalog['items']:
        asset = item['asset_id']
        source = {'commit': catalog['source']['commit']}
        if tree_oids is not None:
            source['tree_oid'] = tree_oids[asset]
        results.append({'id': asset, 'type': identity(asset), 'source': source,
                        'review': {'primary_conclusion': item['primary_conclusion'], 'remark': item['remark']},
                        'scope': 'complete_package'})
    manifest = {'schema': SCHEMA, 'release_id': release_id, 'publisher': publisher, 'statement': statement,
                'method': _method(catalog), 'source': copy.deepcopy(catalog['source']),
                'standard': standard_identity(), 'results': results, 'exceptions': [],
                'catalog': copy.deepcopy(catalog)}
    return validate(manifest)


def summary(manifest):
    """Counts from validated per-asset conclusions, never historical categories."""
    validate(manifest)
    items = manifest['catalog']['items']
    counts = _counts(items)
    return {'schema': SCHEMA, 'release_id': manifest['release_id'], 'source': copy.deepcopy(manifest['source']),
            'total_assets': len(items), 'review_recorded_count': len(items), 'primary_counts': counts,
            'first_setup_groups': _groups(counts), 'selectable_count': len(manifest['results']),
            'scope': 'complete_package', 'automatic_blocking': False, 'automatic_installation': False,
            'grants_execution_permissions': False, 'runtime_certified': False,
            'counts_meaning': 'Exclusive review conclusions, not security vulnerability counts or severity ratings; '
                              'specific issues include documentation and implementation quality. '
                              'Recorded static analysis is not runtime certification.'}


def builtin_review_release():
    """Read the shipped static catalog without fetching or trusting any asset."""
    catalog = json.loads(files('ach').joinpath('resources', 'review-catalog.json').read_text(encoding='utf-8'))
    return build_review_release(catalog, release_id='workbuddy-first-run-' + catalog['source']['commit'],
        publisher='ACH', statement='既有静态审查参考，具体备注涵盖资料与实现问题，614 个备注不等于 614 个漏洞。选择不授予执行权限。')
