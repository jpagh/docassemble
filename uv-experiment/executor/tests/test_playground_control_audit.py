"""Exact worker audit ownership and stable descriptor policy; private IO stays root-only."""
import os
from pathlib import Path
import pwd
import stat

import pytest

from playground_audit_fixture import worker_audit
from playground_overlay_fixture import ROOT


@pytest.fixture
def audit_helper(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_audit
    return playground_control_audit


def descriptor_count():
    return len(os.listdir('/proc/self/fd'))


@pytest.mark.parametrize('mode', [0o600, 0o644])
def test_audit_accepts_exact_configured_worker_and_keeps_private_root_requirement(audit_helper, worker_audit, mode):
    from playground_control_handoff import private_read
    path = worker_audit(b'synthetic\xff\r\n')
    path.chmod(mode)
    account = pwd.getpwnam(os.environ.get('DA_ENVIRONMENT_USER', 'da-environment'))
    before = path.stat()
    assert (before.st_uid, before.st_gid) == (account.pw_uid, account.pw_gid) and before.st_uid != 0
    assert stat.S_ISREG(before.st_mode) and before.st_nlink == 1
    count = descriptor_count()
    with audit_helper.audit_span(path) as raw:
        assert raw == b'synthetic\xff\r\n'
    assert audit_helper.read_audit(path) == raw
    with pytest.raises(AssertionError, match='untrusted proof mode/owner'):
        private_read(path, modes=(0o600, 0o644))
    assert descriptor_count() == count
    assert audit_helper._identity(path.stat()) == audit_helper._identity(before)


@pytest.mark.parametrize('mutation', ['root-owner', 'foreign-owner', 'foreign-group', 'mode-400', 'mode-640',
    'mode-664', 'mode-602', 'special-mode', 'hardlink', 'symlink', 'directory', 'fifo', 'oversized',
    'parent-owner', 'parent-group-write', 'parent-world-write', 'parent-sticky-write', 'parent-symlink'])
def test_audit_refuses_untrusted_owner_mode_type_links_size_and_every_parent(audit_helper, worker_audit, mutation):
    path = worker_audit()
    if mutation.endswith('owner') and not mutation.startswith('parent'):
        foreign = pwd.getpwnam('nobody' if path.stat().st_uid != pwd.getpwnam('nobody').pw_uid else 'da-environment')
        os.chown(path, 0 if mutation == 'root-owner' else foreign.pw_uid, -1)
    elif mutation == 'foreign-group':
        os.chown(path, -1, path.stat().st_gid + 1)
    elif mutation.startswith('mode-'):
        path.chmod(int(mutation.removeprefix('mode-'), 8))
    elif mutation == 'special-mode':
        path.chmod(0o4644)
    elif mutation == 'hardlink':
        os.link(path, path.parent / 'alias')
    elif mutation == 'symlink':
        path.rename(path.parent / 'original')
        path.symlink_to(path.parent / 'original')
    elif mutation in ('directory', 'fifo'):
        path.unlink()
        path.mkdir() if mutation == 'directory' else os.mkfifo(path)
    elif mutation == 'oversized':
        with path.open('wb') as output:
            output.truncate(audit_helper.MAX_BYTES + 1)
    elif mutation == 'parent-owner':
        os.chown(path.parent, path.stat().st_uid, -1)
    elif mutation == 'parent-symlink':
        alias = path.parent / 'alias'
        alias.symlink_to(path.parent, target_is_directory=True)
        path = alias / path.name
    else:
        path.parent.chmod({'parent-group-write': 0o775, 'parent-world-write': 0o757,
                           'parent-sticky-write': 0o1777}[mutation])
    count = descriptor_count()
    with pytest.raises((AssertionError, OSError)):
        audit_helper.read_audit(path)
    assert descriptor_count() == count


@pytest.mark.parametrize('mutation', ['append', 'inplace', 'truncate', 'rewrite-original', 'replace',
                                     'symlink', 'hardlink', 'mode', 'parent-mode'])
def test_audit_span_refuses_mutation_after_single_byte_read(audit_helper, worker_audit, mutation):
    path = worker_audit(b'original')
    count = descriptor_count()
    with pytest.raises((AssertionError, OSError)), audit_helper.audit_span(path) as raw:
        assert raw == b'original'
        if mutation == 'append':
            with path.open('ab') as output:
                output.write(b'new')
        elif mutation == 'inplace':
            with path.open('r+b') as output:
                output.write(b'changed!')
        elif mutation == 'truncate':
            with path.open('wb'):
                pass
        elif mutation == 'rewrite-original':
            before = path.stat()
            path.write_bytes(raw)
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        elif mutation in ('replace', 'symlink'):
            replacement = path.parent / 'replacement'
            replacement.write_bytes(raw)
            os.chown(replacement, path.stat().st_uid, path.stat().st_gid)
            replacement.chmod(0o644)
            path.unlink()
            replacement.rename(path) if mutation == 'replace' else path.symlink_to(replacement)
        elif mutation == 'hardlink':
            os.link(path, path.parent / 'alias')
        elif mutation == 'mode':
            path.chmod(0o600)  # Both individually allowed modes, but not a stable snapshot.
        elif mutation == 'parent-mode':
            path.parent.chmod(0o700)
    assert descriptor_count() == count


def test_audit_span_refuses_safe_ancestor_replacement(audit_helper, worker_audit):
    path = worker_audit()
    parent = path.parent / 'nested'
    parent.mkdir()
    nested = parent / path.name
    path.rename(nested)
    with pytest.raises(AssertionError, match='parent path replaced'), audit_helper.audit_span(nested):
        parent.rename(path.parent / 'old')
        parent.mkdir()


def test_audit_refuses_append_during_read_without_leaking_descriptors(audit_helper, worker_audit, monkeypatch):
    path = worker_audit()
    original = os.read
    changed = False
    def read(fd, size):
        nonlocal changed
        raw = original(fd, size)
        if raw and not changed and os.readlink('/proc/self/fd/' + str(fd)) == str(path):
            changed = True
            with path.open('ab') as output:
                output.write(b'new')
        return raw
    monkeypatch.setattr(audit_helper.os, 'read', read)
    count = descriptor_count()
    with pytest.raises(AssertionError):
        audit_helper.read_audit(path)
    assert changed and descriptor_count() == count


@pytest.mark.parametrize('account', ['root', 'missing-playground-audit-worker'])
def test_audit_never_falls_back_from_configured_worker(audit_helper, monkeypatch, account):
    monkeypatch.setenv('DA_ENVIRONMENT_USER', account)
    with pytest.raises((AssertionError, KeyError)):
        audit_helper.read_audit(Path('/var/log/nonexistent-synthetic-audit'))


def test_audit_rejects_real_nonroot_tmp_path_without_fake_parent_ownership(audit_helper, tmp_path):
    if os.geteuid() == 0:
        pytest.skip('native nonroot root-parent refusal runs separately')
    path = tmp_path / 'audit'
    path.write_bytes(b'synthetic')
    count = descriptor_count()
    with pytest.raises(AssertionError, match='untrusted audit parent'):
        audit_helper.read_audit(path)
    assert descriptor_count() == count


@pytest.mark.parametrize('mode', [0o600, 0o644])
def test_final_audit_wrapper_authenticates_worker_bytes_exact_hash_and_one_version(audit_helper, worker_audit, monkeypatch, mode):
    import playground_control_authority as authority
    from playground_control_handoff import sha
    prefix = b'original\xff\r\n'
    path = worker_audit(prefix)
    path.chmod(mode)
    monkeypatch.setattr(authority, 'AUDIT', path)
    assert authority.assert_control_audit(sha(prefix)) == sha(prefix)
    path.write_bytes(prefix + b'0\t--version\n')
    assert authority.assert_control_audit(sha(prefix), restart=True) == sha(path.read_bytes())
    with path.open('ab') as output:
        output.write(b'0\t--version\n')
    with pytest.raises(AssertionError, match='prefix changed'):
        authority.assert_control_audit(sha(prefix), restart=True)
    path.write_bytes(prefix + b'0\t--version\n')
    os.chown(path, 0, 0)
    with pytest.raises(AssertionError, match='untrusted audit owner'):
        authority.assert_control_audit(sha(prefix), restart=True)
