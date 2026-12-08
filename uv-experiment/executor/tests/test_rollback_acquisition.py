"""Rollback proof retries only measured pre-work mutation-flock contention."""
import importlib
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
from unittest.mock import Mock

import pytest

from docassemble_executor.authority import MutationLock, RuntimeLock
from docassemble_executor.installation import InstallationBusy, InstallationPoller
from docassemble_executor.paths import ExecutorPaths


@pytest.fixture
def proof(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / 'preparation'))
    module = importlib.import_module('rollback_acquisition')
    for name, path in {'DA_ROOT': tmp_path, 'DA_MANAGED_STATE_DIR': tmp_path / 'state',
                       'DA_RUN_DIR': tmp_path / 'run', 'UV_CACHE_DIR': tmp_path / 'cache',
                       'DA_LOG_DIR': tmp_path / 'log'}.items():
        monkeypatch.setenv(name, str(path))
    paths = ExecutorPaths.from_env()
    paths.ensure_directories()
    poller = InstallationPoller(SimpleNamespace(), paths, tmp_path, tmp_path)
    turn = Mock(return_value='reported')
    monkeypatch.setattr(poller, '_run_once_locked', turn)
    return module, paths, poller, turn


def wait(proof, **kwargs):
    module, _, poller, _ = proof
    return module.run_once_after_contention(poller, observe=lambda: {'revision': 'r', 'attempt': 'a',
                                           'journal': 'unchanged', 'uv': 'unchanged'},
                                           record=lambda _: None, **kwargs)


def test_rollback_acquisition_first_nonbusy_result_is_final(proof):
    assert wait(proof) == 'reported'
    proof[3].assert_called_once_with(retain_live_health=False)
    proof[3].return_value = 'blocked'
    assert wait(proof) == 'blocked'
    assert proof[3].call_count == 2


def test_rollback_acquisition_real_flock_deadline_does_no_installation_work(proof):
    module, paths, poller, turn = proof
    records = []
    with MutationLock(paths.state_dir):
        with pytest.raises(TimeoutError, match='acquisition deadline'):
            module.run_once_after_contention(poller, observe=lambda: {'revision': 'r', 'attempt': 'a'},
                                             record=records.append, wait_seconds=0.03)
        turn.assert_not_called()
    assert records and all(r['pending'] == {'revision': 'r', 'attempt': 'a'} for r in records)
    assert wait(proof) == 'reported'
    turn.assert_called_once_with(retain_live_health=False)


def test_rollback_acquisition_surviving_inherited_descriptor_remains_authority(proof):
    module, paths, poller, turn = proof
    records = []
    with MutationLock(paths.state_dir) as lock:
        child = subprocess.Popen([sys.executable, '-c',
                                  "import sys; print('ready', flush=True); sys.stdin.readline()"],
                                 pass_fds=(lock.fd,), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 text=True)
        assert child.stdout.readline().strip() == 'ready'
    try:
        holders = module.lock_holders(paths.state_dir, pids=[child.pid])
        assert holders['holders'][0]['pid'] == child.pid
        assert holders['holders'][0]['start_time_ticks']
        assert holders['holders'][0]['fd_locks']
        assert holders['device'] == (paths.state_dir / 'mutation.lock').stat().st_dev
        with pytest.raises(TimeoutError):
            module.run_once_after_contention(poller, observe=lambda: {'attempt': 'a'},
                                             record=records.append, wait_seconds=0.02)
        turn.assert_not_called()
    finally:
        child.stdin.write('\n'); child.stdin.flush()
        child.wait(timeout=5)
        child.stdin.close(); child.stdout.close()
    assert wait(proof) == 'reported'
    turn.assert_called_once_with(retain_live_health=False)


def test_rollback_acquisition_waits_for_genuine_subprocess_exit(proof):
    module, paths, poller, turn = proof
    child = subprocess.Popen([sys.executable, '-c',
                              "import fcntl,sys,time; f=open(sys.argv[1],'a'); "
                              "fcntl.flock(f,fcntl.LOCK_EX); print('ready',flush=True); time.sleep(.12)",
                              str(paths.state_dir / 'mutation.lock')], stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == 'ready'
    records = []
    try:
        assert module.run_once_after_contention(poller, observe=lambda: {'attempt': 'a'},
                                                record=records.append, wait_seconds=2) == 'reported'
        assert records and child.wait(timeout=5) == 0
        turn.assert_called_once_with(retain_live_health=False)
    finally:
        child.wait(timeout=5); child.stdout.close()


def test_rollback_acquisition_pending_or_journal_or_uv_change_fails_without_retry(proof):
    module, paths, poller, turn = proof
    observations = iter([{'attempt': 'a', 'uv': 'old'}, {'attempt': 'a', 'uv': 'old'},
                         {'attempt': 'a', 'uv': 'new'}])
    with MutationLock(paths.state_dir):
        with pytest.raises(AssertionError, match='pending state changed'):
            module.run_once_after_contention(poller, observe=lambda: next(observations),
                                             record=lambda _: None, wait_seconds=1)
    turn.assert_not_called()


@pytest.mark.parametrize('error', [InstallationBusy(), BlockingIOError(), PermissionError(), RuntimeError()])
def test_rollback_acquisition_does_not_retry_unrelated_errors(proof, error):
    proof[3].side_effect = error
    with pytest.raises(type(error)) as caught:
        wait(proof)
    assert caught.value is error
    proof[3].assert_called_once_with(retain_live_health=False)


def test_rollback_acquisition_inner_runtime_lock_busy_propagates(proof, monkeypatch):
    _, paths, poller, _ = proof
    calls = []
    def turn(**kwargs):
        calls.append(1)
        with RuntimeLock(paths.state_dir):
            return 'reported'
    monkeypatch.setattr(poller, '_run_once_locked', turn)
    with RuntimeLock(paths.state_dir, shared=True):
        with pytest.raises(BlockingIOError):
            wait(proof)
    assert calls == [1]


def test_rollback_lock_holders_unreadable_fd_is_explicit_not_false_absence(proof, monkeypatch):
    import os
    module, paths, _, _ = proof
    original = Path.stat
    def metadata(path, *args, **kwargs):
        if path == Path('/proc') / str(os.getpid()) / 'fd' / '0':
            raise PermissionError('unrelated fd unreadable')
        return original(path, *args, **kwargs)
    with MutationLock(paths.state_dir):
        monkeypatch.setattr(Path, 'stat', metadata)
        result = module.lock_holders(paths.state_dir, pids=[os.getpid()])
    assert result['holders'][0]['pid'] == os.getpid()
    assert {'pid': os.getpid(), 'fd': '0', 'error': 'PermissionError'} in result['unavailable']
    assert result['identification'] == 'identified'  # Positive matching-fd identity, not proof of absence.


def test_rollback_lock_holders_prefers_matching_kernel_identity(proof, monkeypatch):
    import os
    module, paths, _, _ = proof
    original_read, original_iter = Path.read_text, Path.iterdir
    with MutationLock(paths.state_dir):
        lock = (paths.state_dir / 'mutation.lock').stat()
        line = f'1: FLOCK ADVISORY WRITE {os.getpid()} {os.major(lock.st_dev):02x}:{os.minor(lock.st_dev):02x}:{lock.st_ino} 0 EOF\n'
        def read(path, *args, **kwargs):
            if path == Path('/proc/locks'):
                return line + '2: FLOCK ADVISORY WRITE 1 00:00:0 0 EOF\n'
            return original_read(path, *args, **kwargs)
        def directories(path):
            assert path != Path('/proc'), 'matching owner must not require wider scan'
            return original_iter(path)
        monkeypatch.setattr(Path, 'read_text', read)
        monkeypatch.setattr(Path, 'iterdir', directories)
        result = module.lock_holders(paths.state_dir)
    assert result['kernel_locks'] == [{'pid': os.getpid(), 'record': line.rstrip()}]
    assert result['holders'][0]['pid'] == os.getpid()
    assert result['identification'] == 'identified'


def test_rollback_lock_holders_missing_lock_identity_is_fatal(proof):
    module, paths, _, _ = proof
    missing_identity = paths.state_dir / 'missing-identity'
    missing_identity.mkdir()
    with pytest.raises(FileNotFoundError):
        module.lock_holders(missing_identity, pids=[])


def test_rollback_lock_holders_actual_metadata_unreadable_remains_inconclusive(proof, monkeypatch):
    import os
    module, paths, poller, turn = proof
    original = Path.stat
    with MutationLock(paths.state_dir) as lock:
        actual_fd = Path('/proc') / str(os.getpid()) / 'fd' / str(lock.fd)
        def metadata(path, *args, **kwargs):
            if path == actual_fd:
                raise PermissionError('actual lock descriptor unreadable')
            return original(path, *args, **kwargs)
        monkeypatch.setattr(Path, 'stat', metadata)
        result = module.lock_holders(paths.state_dir, pids=[os.getpid()])
        assert result['holders'] == [] and result['identification'] == 'inconclusive'
        assert {'pid': os.getpid(), 'fd': str(lock.fd), 'error': 'PermissionError'} in result['unavailable']
        with pytest.raises(InstallationBusy):
            poller.run_once()
        turn.assert_not_called()  # Diagnostic uncertainty never supplies authority.
