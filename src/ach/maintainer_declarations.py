"""Explicit publisher self-review declarations, not reconstructed old evidence.

Only primary guidance is exposed. Source integrity and host consent remain the
library's responsibilities; this module grants no execution permissions.
"""
from __future__ import annotations
import re
from .importer.workbuddy import _expert_entry
from .local_git_source import relative_path

SCHEMA = 'ach.maintainer-declaration/1'

def is_declaration(value):
    return isinstance(value, dict) and value.get('schema') == SCHEMA

def validate(manifest):
    from .maintainer_results import _require, _hash, _text, _identity, standard_identity
    _require(set(manifest) == {'schema','release_id','publisher','statement','method','source','standard','results','exceptions'}, 'exact declaration fields required')
    for k in ('release_id','publisher','statement'):
        _require(_text(manifest[k]), 'publisher self-review statement required')
    method = manifest['method']
    _require(isinstance(method,dict) and set(method)=={'version','digest'} and _text(method['version']) and _hash(method['digest']), 'declared method identity required')
    source = manifest['source']
    _require(isinstance(source,dict) and set(source)=={'repository','commit'} and _text(source['repository']) and _hash(source['commit'],40), 'fixed source required')
    _require(manifest['standard']==standard_identity(), 'reference standard mismatch')
    _require(isinstance(manifest['results'],list) and isinstance(manifest['exceptions'],list), 'declaration lists required')
    seen=set()
    for item in manifest['results']:
        _require(isinstance(item,dict) and set(item)=={'id','type','source','category','declaration'}, 'no fabricated historical binding fields allowed')
        _require(_identity(item['id'])==item['type'] and item['id'] not in seen, 'invalid/duplicate declaration ID')
        seen.add(item['id'])
        s=item['source']
        _require(isinstance(s,dict) and set(s)=={'commit','tree_oid'} and s['commit']==source['commit'] and _hash(s['tree_oid'],40), 'fixed package tree required')
        d=item['declaration']
        _require(item['category']=='original', 'limited/sanitized content needs a separate explicit projection; no original fallback')
        _require(isinstance(d,dict) and set(d)=={'decision','scope','note'} and d['decision']=='maintainer_self_reviewed_reference' and d['scope']=='primary_guidance_entry' and _text(d['note']), 'explicit narrow self-review scope required')
    for item in manifest['exceptions']:
        _require(isinstance(item,dict) and set(item)=={'id','category','state','reason'}, 'exact declaration exception fields required')
        _identity(item['id']); _require(item['id'] not in seen,'duplicate declaration ID');seen.add(item['id'])
        _require(item['category'] in {'sanitized','scope_limited','hold','skip'} and _text(item['reason']), 'unsupported exception category')
        expected='excluded' if item['category'] in {'hold','skip'} else 'unsupported_scope'
        _require(item['state']==expected,'exception cannot become enabled')
    return manifest

def entry_path(item, contents):
    paths=set(contents)
    for path in paths:
        relative_path(path)
    def text(path):
        value=contents[path].decode('utf-8')
        if '\0' in value:
            raise ValueError('opaque guidance/metadata unsupported')
        return value
    if item['type']=='skill':
        path='SKILL.md' if 'SKILL.md' in paths else ''
        if path and re.fullmatch(r'---\r?\n.*?\r?\n---\s*<!--\s*Main content in SKILLS\.md\s*-->\s*',text(path),flags=re.DOTALL) and 'SKILLS.md' in paths:
            path='SKILLS.md'
    else:
        path=_expert_entry(paths,text)
    if not path:
        raise ValueError('unsupported_scope: primary guidance entry missing; no recursive fallback')
    relative_path(path)
    text(path)
    return path

def acquired_tree_oid(inventory, contents):
    """Rebuild the fixed Git tree from actual bytes, never trust a mutable receipt."""
    import hashlib
    def oid(kind, raw):
        return hashlib.sha1(kind + b' ' + str(len(raw)).encode() + b'\0' + raw).digest()
    root = {}
    for file in inventory:
        relative_path(file['path'])
        node = root
        parts = file['path'].split('/')
        for part in parts[:-1]:
            child = node.setdefault(part, {})
            if not isinstance(child, dict):
                raise ValueError('file/directory collision')
            node = child
        if parts[-1] in node:
            raise ValueError('duplicate tree member')
        node[parts[-1]] = (file['mode'], oid(b'blob', contents[file['path']]))
    def tree(node):
        raw = b''
        for name, value in sorted(node.items(), key=lambda pair: (pair[0] + ('/' if isinstance(pair[1], dict) else '')).encode('utf-8')):
            mode, identity = ('40000', tree(value)) if isinstance(value, dict) else value
            raw += mode.encode() + b' ' + name.encode('utf-8') + b'\0' + identity
        return oid(b'tree', raw)
    return tree(root).hex()
