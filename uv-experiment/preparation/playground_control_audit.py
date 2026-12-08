"""Stable diagnostic audit bytes owned by the configured preparation worker.

The fixture audit is not root-private handoff evidence. Its exact original hash
(and restart suffix) is authenticated by the caller, never by ownership alone.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import pwd
import stat

from playground_control_handoff import MAX_BYTES


def _identity(info):
    return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode,
            info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _directory_metadata(fd):
    info = os.fstat(fd)
    assert stat.S_ISDIR(info.st_mode) and info.st_uid == 0 and not info.st_mode & 0o022, 'untrusted audit parent'
    return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode)


def _audit_metadata(fd, owner):
    info = os.fstat(fd)
    assert (info.st_uid, info.st_gid) == owner, 'untrusted audit owner'
    assert stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) in (0o600, 0o644), 'untrusted audit type/mode'
    assert info.st_nlink == 1 and 0 <= info.st_size <= MAX_BYTES, 'untrusted audit links/size'
    return info


@contextmanager
def audit_span(path):
    """Read once; retain nofollow descriptors and verify freshness at span close.

    Every parent must be root-owned and non-group/world-writable, including the
    root directory. No sticky-directory exemption or alternate owner is allowed.
    Only this bounded snapshot's bytes may be used while the span is open.
    """
    path = Path(path)
    assert path.is_absolute() and '..' not in path.parts and path.name, 'untrusted audit path'
    account = pwd.getpwnam(os.environ.get('DA_ENVIRONMENT_USER', 'da-environment'))
    owner = (account.pw_uid, account.pw_gid)
    assert owner[0] != 0, 'audit preparation worker must be nonroot'
    directories, fd = [], None
    try:
        parent = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        directories.append((None, parent, None))
        directories[-1] = (None, parent, _directory_metadata(parent))
        for name in path.parent.parts[1:]:
            child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
            directories.append((name, child, None))
            directories[-1] = (name, child, _directory_metadata(child))
            parent = child
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        before = _audit_metadata(fd, owner)

        def stable():
            after = _audit_metadata(fd, owner)
            assert _identity(before) == _identity(after), 'audit changed during span'
            named = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            assert _identity(after) == _identity(named), 'audit path replaced/changed'
            for index, (name, handle, original) in enumerate(directories):
                assert _directory_metadata(handle) == original, 'audit parent metadata changed'
                if index:
                    named = os.stat(name, dir_fd=directories[index - 1][1], follow_symlinks=False)
                    assert (named.st_dev, named.st_ino, named.st_uid, named.st_gid, named.st_mode) == original, 'audit parent path replaced'

        stable()
        chunks, size = [], 0
        while raw := os.read(fd, min(65536, MAX_BYTES + 1 - size)):
            chunks.append(raw)
            size += len(raw)
            assert size <= MAX_BYTES, 'audit read exceeds bound'
        assert size == before.st_size, 'audit read incomplete/changed'
        stable()
        yield b''.join(chunks)
        stable()
    finally:
        if fd is not None:
            os.close(fd)
        for _, handle, _ in reversed(directories):
            os.close(handle)


def read_audit(path):
    """One bounded diagnostic read, with the same metadata policy as audit_span."""
    with audit_span(path) as raw:
        return raw
