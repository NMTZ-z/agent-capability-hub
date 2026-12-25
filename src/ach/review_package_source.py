"""Bounded streaming complete-package copies. No checkout, hooks or execution.

This opt-in helper does not change the old strict reader's limits. Callers must
bind plan.source to their explicitly confirmed manifest, and publish staging
atomically. Extra files and extra empty directories are refused.
"""
from __future__ import annotations
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import json

from .local_git_source import (read_regular, relative_path, safe_path, write_once,
                               MAX_TREE_OUTPUT_BYTES)

DEFAULT_MAX_FILES = 10000
DEFAULT_MAX_PACKAGE_BYTES = 512 * 1024**2
DEFAULT_MAX_FILE_BYTES = 128 * 1024**2
CHUNK = 1024 * 1024
LFS_PREFIX = b'version https://git-lfs.github.com/spec/v1\n'


def _limits(max_files, max_package_bytes, max_file_bytes):
    result = dict(max_files=max_files, max_package_bytes=max_package_bytes,
                  max_file_bytes=max_file_bytes)
    if any(type(n) is not int or n < 1 for n in result.values()):
        raise ValueError('positive bounded package limits required')
    return result


def _oid(kind, data):
    return hashlib.sha1(kind + b' ' + str(len(data)).encode() + b'\0' + data).hexdigest()


def _tree_oid(files):
    root = {}
    for f in files:
        parts = relative_path(f['path']).split('/')
        node = root
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise ValueError('file/directory collision')
        if parts[-1] in node:
            raise ValueError('duplicate package path')
        node[parts[-1]] = (f['mode'], f['blob_oid'])
    def tree(node):
        rows = []
        for name, value in sorted(node.items(), key=lambda p: (p[0] + ('/' if isinstance(p[1], dict) else '')).encode()):
            mode, oid = ('40000', tree(value)) if isinstance(value, dict) else value
            rows.append(mode.encode() + b' ' + name.encode() + b'\0' + bytes.fromhex(oid))
        return _oid(b'tree', b''.join(rows))
    return tree(root)


def validate_plan(plan):
    if not isinstance(plan, dict) or set(plan) != {'source','package_id','files','total_bytes','limits'}:
        raise ValueError('exact package plan required')
    limits = plan['limits']
    if not isinstance(limits, dict) or set(limits) != {'max_files','max_package_bytes','max_file_bytes'}:
        raise ValueError('bounded package limits required')
    _limits(**limits)
    parts = relative_path(plan['package_id']).split('/')
    if len(parts) != 2 or parts[0] not in {'skills','experts'}:
        raise ValueError('typed package ID required')
    source = plan['source']
    if (not isinstance(source, dict) or set(source) != {'commit','tree_oid'}
            or any(not isinstance(v,str) or not re.fullmatch('[0-9a-f]{40}',v) for v in source.values())):
        raise ValueError('fixed source identity required')
    files = plan['files']
    if not isinstance(files,list) or len(files) > limits['max_files']:
        raise ValueError('package file capacity exceeded')
    total = 0
    for f in files:
        if not isinstance(f,dict) or set(f) != {'path','mode','bytes','blob_oid'}:
            raise ValueError('exact source file identity required')
        relative_path(f['path'])
        if (f['mode'] not in {'100644','100755'} or type(f['bytes']) is not int or f['bytes'] < 0
                or not isinstance(f['blob_oid'],str) or not re.fullmatch('[0-9a-f]{40}',f['blob_oid'])):
            raise ValueError('invalid source file identity')
        if f['bytes'] > limits['max_file_bytes']:
            raise ValueError('source file capacity exceeded')
        total += f['bytes']
    if total > limits['max_package_bytes']:
        raise ValueError('package byte capacity exceeded')
    if type(plan['total_bytes']) is not int or total != plan['total_bytes']:
        raise ValueError('package total size mismatch')
    if [f['path'] for f in files] != sorted(f['path'] for f in files):
        raise ValueError('sorted source inventory required')
    if _tree_oid(files) != source['tree_oid']:
        raise ValueError('package inventory does not match fixed Git tree')
    return plan


def preview_package(snapshot, package_id, *, max_files=DEFAULT_MAX_FILES,
                    max_package_bytes=DEFAULT_MAX_PACKAGE_BYTES,
                    max_file_bytes=DEFAULT_MAX_FILE_BYTES):
    limits = _limits(max_files,max_package_bytes,max_file_bytes)
    parts = relative_path(package_id).split('/')
    if len(parts) != 2 or parts[0] not in {'skills','experts'}:
        raise ValueError('typed package ID required')
    oid = snapshot.root_tree()
    for part in parts:
        found = [e for e in snapshot.tree(oid) if e[0] == part]
        if len(found) != 1 or found[0][1] != '40000':
            raise ValueError('package directory missing or unsupported')
        oid = found[0][2]
    files, total = [], 0
    raw = snapshot.package_inventory(oid, max_output_bytes=MAX_TREE_OUTPUT_BYTES)
    seen = set()
    for record in raw.split(b'\0'):
        if not record:
            continue
        try:
            header, encoded_path = record.split(b'\t', 1)
            mode_bytes, kind_bytes, child_bytes, size_bytes = header.split()
            mode, kind, child = mode_bytes.decode('ascii'), kind_bytes.decode('ascii'), child_bytes.decode('ascii')
            path = relative_path(encoded_path.decode('utf-8'))
        except (ValueError, UnicodeDecodeError) as error:
            raise ValueError('invalid fixed Git tree inventory record') from error
        if (not re.fullmatch('[0-9a-f]{40}', child) or path in seen
                or (mode, kind) not in {('100644', 'blob'), ('100755', 'blob')}):
            raise ValueError(f'source links and submodules unsupported: {path} mode={mode}')
        if path.count('/') > 20:
            raise ValueError('source tree depth exceeded')
        seen.add(path)
        if len(files) >= max_files:
            raise ValueError(f'package file capacity exceeded at {path}: count={len(files)+1} limit={max_files}')
        if not size_bytes.isdigit():
            raise ValueError(f'invalid fixed Git blob size: {path}')
        size = int(size_bytes)
        if size > max_file_bytes:
            raise ValueError(f'source file capacity exceeded: {path} bytes={size} limit={max_file_bytes}')
        total += size
        if total > max_package_bytes:
            raise ValueError(f'package byte capacity exceeded at {path}: total={total} limit={max_package_bytes}')
        files.append(dict(path=path, mode=mode, bytes=size, blob_oid=child))
    return validate_plan(dict(source=dict(commit=snapshot.commit,tree_oid=oid),
                              package_id=package_id,files=sorted(files,key=lambda f:f['path']),
                              total_bytes=total,limits=limits))


def _stream_file(stream, f, destination=None):
    blob = hashlib.sha1(b'blob ' + str(f['bytes']).encode() + b'\0')
    sha = hashlib.sha256()
    size, prefix = 0, b''
    while True:
        raw = stream.read(min(CHUNK, f['bytes'] - size + 1))
        if not raw:
            break
        size += len(raw)
        if size > f['bytes']:
            raise ValueError('source file exceeds declared size')
        if len(prefix) < len(LFS_PREFIX):
            prefix += raw[:len(LFS_PREFIX)-len(prefix)]
        if prefix == LFS_PREFIX:
            raise ValueError(f"LFS pointer unsupported; no implicit fetching: {f['path']}")
        blob.update(raw); sha.update(raw)
        if destination is not None:
            destination.write(raw)
    if size != f['bytes'] or blob.hexdigest() != f['blob_oid']:
        raise ValueError('source blob size/hash mismatch')
    return {**f,'sha256':sha.hexdigest()}


def _transfer_slot(directory, f):
    directory = Path(directory)
    key = hashlib.sha256(str(directory).encode()).hexdigest()
    slots = safe_path(directory.parent, directory.parent / ('.ach-transfers-' + key))
    token = hashlib.sha256(json.dumps(f,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return slots, token


def _transfer_owner(directory, f, token):
    return {'schema': 'ach.package-transfer-slot/1',
            'directory': hashlib.sha256(str(Path(directory)).encode()).hexdigest(),
            'token': token, 'file_identity': hashlib.sha256(
                json.dumps(f, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}


def _valid_transfer_owner(directory, f, slots, token):
    owner_path = safe_path(slots, slots / (token + '.owner'))
    if not owner_path.exists():
        return False
    raw, _ = read_regular(slots, token + '.owner', 4096)
    try:
        return json.loads(raw) == _transfer_owner(directory, f, token)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False


def validate_transfer_slots(directory, plan):
    """Accept only the deterministic, owner-bound slots for this package."""
    expected_slots = None
    expected = {}
    for file in plan['files']:
        slots, token = _transfer_slot(directory, file)
        if expected_slots is not None and slots != expected_slots:
            raise ValueError('inconsistent transfer slot directory')
        expected_slots = slots
        expected[token] = file
    if expected_slots is None:
        return
    if expected_slots.is_symlink():
        raise ValueError('unrecognized transfer slot directory refused')
    if not expected_slots.exists():
        return
    info = expected_slots.lstat()
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
        raise ValueError('unrecognized transfer slot directory refused')
    allowed_names = {name for token in expected for name in (token, token + '.owner')}
    if any(path.name not in allowed_names for path in expected_slots.iterdir()):
        raise ValueError('unrecognized transfer slot content refused')
    for token, file in expected.items():
        owner = expected_slots / (token + '.owner')
        slot = expected_slots / token
        if slot.exists() or slot.is_symlink():
            if not _valid_transfer_owner(directory, file, expected_slots, token):
                raise ValueError('transfer slot owner binding mismatch; contents preserved')
            slot_info = slot.lstat()
            if not stat.S_ISREG(slot_info.st_mode):
                raise ValueError('nonregular transfer slot refused')
            if slot_info.st_nlink == 2:
                target = safe_path(directory, Path(directory) / file['path'])
                if not target.exists() or not os.path.samestat(slot_info, target.lstat()):
                    raise ValueError('unrecognized transfer hardlink refused')
            elif slot_info.st_nlink != 1:
                raise ValueError('unrecognized transfer hardlink refused')
        if owner.exists() or owner.is_symlink():
            if not _valid_transfer_owner(directory, file, expected_slots, token):
                raise ValueError('transfer slot owner binding mismatch; contents preserved')


def _recover_transfer(directory, f, *, remove_partial=True):
    """Only recover this exact destination/file identity's private transfer slot."""
    directory = Path(directory)
    slots, token = _transfer_slot(directory, f)
    if not slots.exists():
        return
    slot = safe_path(slots, slots / token)
    if slot.exists():
        info = slot.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ValueError('nonregular transfer slot refused')
        if info.st_nlink != 1:
            target = safe_path(directory, directory / f['path'])
            if info.st_nlink != 2 or not target.exists() or not os.path.samestat(info, target.lstat()):
                raise ValueError('unrecognized transfer hardlink refused')
            slot.unlink()
            if _valid_transfer_owner(directory, f, slots, token):
                (slots / (token + '.owner')).unlink()
        elif remove_partial:
            slot.unlink()
            if _valid_transfer_owner(directory, f, slots, token):
                (slots / (token + '.owner')).unlink()
    try:
        slots.rmdir()
    except OSError:
        pass  # Never remove another transfer's slot or foreign files.


def _write_stream(stream, f, directory, *, resume_partial=False):
    # A deterministic private slot outside package inventories is recoverable
    # both before publication and after link but before unlink (nlink == 2).
    descriptors = []
    slot_fd = None
    temporary = None
    published = False
    slots, token = _transfer_slot(directory, f)
    _recover_transfer(directory, f, remove_partial=not resume_partial)
    try:
        descriptors.append(os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
        parts = relative_path(f['path']).split('/')
        for part in parts[:-1]:
            try:
                os.mkdir(part, dir_fd=descriptors[-1])
            except FileExistsError:
                pass
            descriptors.append(os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                       dir_fd=descriptors[-1]))
        parent = descriptors[-1]
        slots.mkdir(mode=0o700, exist_ok=True)
        slot_fd = os.open(slots, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        if resume_partial:
            info = os.fstat(slot_fd)
            if stat.S_IMODE(info.st_mode) & 0o077:
                raise ValueError('transfer slot directory is not private')
            owner_path = safe_path(slots, slots / (token + '.owner'))
            owner_exists = owner_path.exists()
            slot_path = safe_path(slots, slots / token)
            if slot_path.exists() and not owner_exists:
                raise ValueError('unowned partial transfer slot preserved')
            if owner_exists and not _valid_transfer_owner(directory, f, slots, token):
                raise ValueError('transfer slot owner binding mismatch; contents preserved')
            if not owner_exists:
                owner_bytes = json.dumps(_transfer_owner(directory, f, token), sort_keys=True,
                                         separators=(',', ':')).encode()
                write_once(slots, token + '.owner', owner_bytes)
        try:
            fd = os.open(token, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=slot_fd)
            os.fchmod(fd, 0o600)
            existing_bytes = 0
            temporary = token
        except FileExistsError:
            if not resume_partial:
                raise
            fd = os.open(token, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=slot_fd)
            info = os.fstat(fd)
            allowed_modes = {0o600, 0o755 if f['mode'] == '100755' else 0o644}
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or stat.S_IMODE(info.st_mode) not in allowed_modes or info.st_size > f['bytes']):
                os.close(fd)
                raise ValueError('unrecognized partial transfer slot refused')
            existing_bytes = info.st_size
            temporary = token
        with os.fdopen(fd, 'r+b') as out:
            blob = hashlib.sha1(b'blob ' + str(f['bytes']).encode() + b'\0')
            sha = hashlib.sha256(); size = 0; prefix = b''
            remaining_existing = existing_bytes
            while chunk := stream.read(min(CHUNK, f['bytes'] - size + 1)):
                size += len(chunk)
                if size > f['bytes']:
                    raise ValueError('source file exceeds declared size')
                if len(prefix) < len(LFS_PREFIX):
                    prefix += chunk[:len(LFS_PREFIX)-len(prefix)]
                if prefix == LFS_PREFIX:
                    raise ValueError(f"LFS pointer unsupported; no implicit fetching: {f['path']}")
                reused = min(len(chunk), remaining_existing)
                if reused:
                    if out.read(reused) != chunk[:reused]:
                        raise ValueError('partial transfer bytes differ from fixed source')
                    remaining_existing -= reused
                if len(chunk) > reused:
                    out.write(chunk[reused:])
                blob.update(chunk); sha.update(chunk)
            if size != f['bytes'] or remaining_existing or blob.hexdigest() != f['blob_oid']:
                raise ValueError('source blob size/hash mismatch')
            out.flush(); os.fsync(out.fileno())
            os.fchmod(out.fileno(), 0o755 if f['mode'] == '100755' else 0o644)
            result = {**f, 'sha256': sha.hexdigest()}
        os.link(token, parts[-1], src_dir_fd=slot_fd, dst_dir_fd=parent, follow_symlinks=False)
        published = True
        return result
    finally:
        if temporary is not None and (not resume_partial or published):
            try:
                os.unlink(temporary, dir_fd=slot_fd)
            except FileNotFoundError:
                pass
            if resume_partial and published:
                owner_path = slots / (token + '.owner')
                if _valid_transfer_owner(directory, f, slots, token):
                    owner_path.unlink()
        if slot_fd is not None:
            os.close(slot_fd)
        for descriptor in reversed(descriptors):
            os.close(descriptor)
        try:
            slots.rmdir()
        except OSError:
            pass


def _open_file(directory, f):
    directory = Path(directory)
    descriptors = []
    try:
        descriptors.append(os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW))
        parts = relative_path(f['path']).split('/')
        for part in parts[:-1]:
            descriptors.append(os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                       dir_fd=descriptors[-1]))
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                     dir_fd=descriptors[-1])
    finally:
        for descriptor in reversed(descriptors):
            os.close(descriptor)
    info = os.fstat(fd)
    mode = '100755' if info.st_mode & 0o111 else '100644'
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or mode != f['mode'] or info.st_size != f['bytes']:
        os.close(fd)
        raise ValueError('nonregular, linked, changed mode or size in package')
    return os.fdopen(fd,'rb')


def _check_layout(directory, plan, *, allow_missing=False):
    directory = Path(directory)
    if directory.resolve() != directory or directory.is_symlink() or not directory.is_dir():
        raise ValueError('regular package directory required')
    expected_files = {f['path'] for f in plan['files']}
    expected_dirs = set()
    for name in expected_files:
        parent = name.rpartition('/')[0]
        while parent and parent not in expected_dirs:
            expected_dirs.add(parent)
            parent = parent.rpartition('/')[0]
    seen_files, seen_dirs = set(),set()
    def error(exc):
        raise exc
    # os.walk yields descendants of the validated root. Convert the parent once per directory.
    for parent, dirs, names in os.walk(directory,followlinks=False,onerror=error):
        rel_parent = Path(parent).relative_to(directory)
        prefix = rel_parent.as_posix() + "/" if rel_parent.parts else ""
        for name in dirs:
            rel = prefix + name
            if os.path.islink(os.path.join(parent, name)) or rel not in expected_dirs:
                raise ValueError('unexpected directory or symlink in package')
            seen_dirs.add(rel)
        for name in names:
            rel = prefix + name
            if rel not in expected_files:
                raise ValueError('unexpected file in package')
            seen_files.add(rel)
    if not allow_missing and (seen_files != expected_files or seen_dirs != expected_dirs):
        raise ValueError('incomplete package layout')


def verify_package(directory, plan):
    validate_plan(plan)
    directory = Path(directory)
    _check_layout(directory,plan)
    result = []
    for f in plan['files']:
        with _open_file(directory,f) as stream:
            result.append(_stream_file(stream,f))
    return result


def _fresh_destination(destination):
    destination = Path(destination)
    if not destination.is_absolute() or destination.parent.resolve() != destination.parent:
        raise ValueError('canonical absolute destination parent required')
    if destination.is_symlink():
        raise ValueError('destination symlink refused')
    safe_path(destination.parent,destination)
    destination.mkdir(parents=False,exist_ok=True)
    if any(destination.iterdir()):
        raise ValueError('fresh empty destination required')
    return destination


def materialize_package(snapshot, plan, destination, *, resume=False, progress=None):
    if type(resume) is not bool or (progress is not None and not callable(progress)):
        raise ValueError('explicit resume flag and optional progress callback required')
    validate_plan(plan)
    if preview_package(snapshot,plan['package_id'],**plan['limits']) != plan:
        raise ValueError('plan differs from fixed source')
    destination = Path(destination)
    existing = {}
    if resume and destination.exists():
        if destination.resolve() != destination or destination.is_symlink() or not destination.is_dir():
            raise ValueError('canonical regular resume destination required')
        for f in plan['files']:
            _recover_transfer(destination, f, remove_partial=False)
        _check_layout(destination, plan, allow_missing=True)
        for f in plan['files']:
            target = destination / f['path']
            if target.exists() or target.is_symlink():
                with _open_file(destination, f) as stream:
                    existing[f['path']] = _stream_file(stream, f)
    else:
        destination = _fresh_destination(destination)
    result = []
    verified_bytes = 0
    for f in plan['files']:
        if f['path'] in existing:
            result.append(existing[f['path']])
        else:
            command = ['git','--no-optional-locks','--no-replace-objects','--git-dir='+str(snapshot.cache),
                       '-c','protocol.allow=never','-c','core.hooksPath='+os.devnull,
                       '-c','core.fsmonitor=false','-c','core.attributesFile='+os.devnull,'cat-file','blob',f['blob_oid']]
            proc = subprocess.Popen(command,env=snapshot.environment,stdout=subprocess.PIPE,stderr=subprocess.PIPE)
            try:
                result.append(_write_stream(proc.stdout,f,destination,resume_partial=resume))
                proc.stdout.close()
                if proc.wait(timeout=30):
                    raise ValueError('fixed Git blob read failed')
            finally:
                if proc.poll() is None:
                    proc.kill(); proc.wait(timeout=30)
                proc.stdout.close(); proc.stderr.close()
        verified_bytes += f['bytes']
        if progress is not None:
            progress({'path': f['path'], 'files_verified': len(result),
                      'bytes_verified': verified_bytes, 'total_files': len(plan['files']),
                      'total_bytes': plan['total_bytes']})
    verify_package(destination,plan)
    return result


def copy_verified_package(source, plan, destination, *, resume=False):
    # Complete preflight before any export, then verify each copied stream again.
    if type(resume) is not bool:
        raise ValueError('explicit resume boolean required')
    verify_package(source, plan)
    destination = Path(destination)
    existing = {}
    if resume and destination.exists():
        if destination.resolve() != destination:
            raise ValueError('canonical destination required')
        for f in plan['files']:
            _recover_transfer(destination, f)
        _check_layout(destination, plan, allow_missing=True)
        for f in plan['files']:
            target = destination / f['path']
            if target.exists() or target.is_symlink():
                with _open_file(destination, f) as stream:
                    existing[f['path']] = _stream_file(stream, f)
    else:
        destination = _fresh_destination(destination)
    result = []
    for f in plan['files']:
        if f['path'] in existing:
            result.append(existing[f['path']])
            continue
        with _open_file(source, f) as stream:
            result.append(_write_stream(stream, f, destination))
    verify_package(destination, plan)
    return result
