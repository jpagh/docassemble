"""Descriptor-bound preparation-worker material, never root-private proof IO."""
import hashlib
import json
import os
import pwd
import stat
from pathlib import Path

from playground_control_handoff import MAX_BYTES, MAX_MATERIAL_BYTES, _open_directory, _same_path
from docassemble.base.managed_preparation import digest


def retained_read(directory, expected, name, observation=None):
    """Authenticate worker-owned manifest and selected bytes for retained verification.

    RegistryBuilder publishes 0600 files as DA_ENVIRONMENT_USER. This contract is
    deliberately separate from the unchanged root-private handoff reader.
    """
    assert name in ('inventory.json', 'installed-material.json')
    if observation is not None:
        observation.reset_retained_reads()
        observation.worker_uid = observation.worker_gid = None
        observation.subcheck = 'file-metadata'
    account = pwd.getpwnam(os.environ.get('DA_ENVIRONMENT_USER', 'da-environment'))
    uid = account.pw_uid
    if observation is not None:
        observation.worker_uid, observation.worker_gid = uid, account.pw_gid
    assert uid != 0, 'retained preparation worker must be nonroot'
    directory = Path(directory)
    parent = _open_directory(directory.parent)
    fd = os.open(directory.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
    def identity(info):
        return (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    def compare(subcheck, slot, equal):
        if observation is not None:
            observation.subcheck = subcheck
            observation.comparisons[slot] = equal
        return equal
    def bound_path(handle, parent_fd, filename):
        if observation is not None:
            observation.subcheck = 'path-binding'
            observation.comparisons['path_binding'] = False
        _same_path(handle, parent_fd, filename)
        if observation is not None: observation.comparisons['path_binding'] = True
    def read(filename):
        limit = MAX_MATERIAL_BYTES if filename == 'installed-material.json' else MAX_BYTES
        role = {'manifest.json': 'manifest', 'inventory.json': 'inventory', 'installed-material.json': 'material'}[filename]
        if observation is not None:
            observation.begin_file_read(role)
            observation.subcheck = 'file-metadata'
        handle = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
        try:
            before = os.fstat(handle)
            if observation is not None: observation.observe(role, 'before', before)
            assert stat.S_ISREG(before.st_mode) and before.st_uid == uid and stat.S_IMODE(before.st_mode) == 0o600
            assert before.st_nlink == 1, 'untrusted retained links/size'
            if observation is not None: observation.subcheck = 'file-size'
            assert before.st_size <= limit, 'untrusted retained links/size'
            chunks, size = [], 0
            while True:
                raw = os.read(handle, min(65536, limit + 1 - size))
                if not raw: break
                chunks.append(raw); size += len(raw)
                if observation is not None: observation.sizes['bytes_read'] = size
                assert size <= limit
            after = os.fstat(handle)
            if observation is not None: observation.observe(role, 'after', after)
            assert compare('snapshot-stability', 'snapshot', identity(before) == identity(after) and size == before.st_size), 'retained bytes changed during read'
            bound_path(handle, fd, filename)
            return b''.join(chunks)
        finally:
            os.close(handle)
    try:
        before = os.fstat(fd)
        if observation is not None:
            observation.observe('parent', 'before', os.fstat(parent))
            observation.observe('bundle', 'before', before)
        assert stat.S_ISDIR(before.st_mode) and before.st_uid == uid and stat.S_IMODE(before.st_mode) == 0o700
        bound_path(fd, parent, directory.name)
        manifest_raw = read('manifest.json')
        if observation is not None: observation.subcheck = 'manifest-identity'
        manifest = json.loads(manifest_raw)
        assert isinstance(manifest, dict) and digest(manifest) == expected, 'retained manifest mismatch'
        raw = read(name)
        if observation is not None: observation.subcheck = 'selected-sha256'
        assert hashlib.sha256(raw).hexdigest() == manifest[name], 'retained material mismatch'
        assert compare('snapshot-stability', 'manifest_snapshot', read('manifest.json') == manifest_raw), 'retained material changed'
        assert compare('snapshot-stability', 'selected_snapshot', read(name) == raw), 'retained material changed'
        after = os.fstat(fd)
        if observation is not None: observation.observe('bundle', 'after', after)
        assert compare('snapshot-stability', 'bundle_snapshot', identity(after) == identity(before)), 'retained directory changed'
        current = _open_directory(directory.parent)
        try:
            parent_after = os.fstat(parent)
            if observation is not None: observation.observe('parent', 'after', parent_after)
            assert compare('snapshot-stability', 'parent_snapshot', identity(os.fstat(current)) == identity(parent_after)), 'retained parent changed'
            bound_path(fd, current, directory.name)
        finally:
            os.close(current)
        return raw
    finally:
        os.close(fd); os.close(parent)
