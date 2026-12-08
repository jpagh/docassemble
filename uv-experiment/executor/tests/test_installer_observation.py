"""Construction observer regression tests; /proc fixtures never stand in for image proof."""
import importlib.util
import json
import os
from pathlib import Path

import pytest

MODULE = Path(__file__).resolve().parents[2] / 'construction/installer_observation.py'
spec = importlib.util.spec_from_file_location('installer_observation_test_source', MODULE)
observer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(observer)


@pytest.fixture
def process(tmp_path):
    proc = tmp_path / '123'
    proc.mkdir()
    (proc / 'ns').mkdir()
    namespace = proc / 'ns/pid'
    namespace.write_bytes(b'namespace')
    executable = tmp_path / 'uv'
    executable.write_bytes(b'unit-test-executable-identity')
    (proc / 'exe').symlink_to(executable)
    (proc / 'status').write_text('Uid:\t77\t77\t77\t77\n')
    (proc / 'stat').write_text('123 (uv name) S ' + ' '.join(['0'] * 18 + ['456'] + ['0'] * 8))
    (proc / 'cmdline').write_bytes(b'uv\0sync\0--frozen\0--no-build\0')
    return proc, executable, observer.namespace_identity(namespace)


def sample(process):
    proc, executable, namespace = process
    return observer.sample_installer(proc, 77, [str(executable)], namespace)


def test_installer_observation_captures_stable_executable_lifetime_uid_and_namespace(process):
    proc, executable, namespace = process
    row, error = sample(process)
    assert error is None
    assert row['pid'] == 123 and row['start_time_ticks'] == 456
    assert row['uid_fields'] == [77] * 4 and row['uid'] == 77
    assert row['pid_namespace'] == namespace
    assert row['executable'] == str(executable)
    assert row['executable_inode'] == executable.stat().st_ino
    assert row['executable_device'] == executable.stat().st_dev
    assert row['argv'] == ['sync', '--frozen', '--no-build']
    assert row['argv_evidence_filtered'] is True
    assert row['observed_at_ns'] > 0
    assert observer.process_start_time(proc) == 456


@pytest.mark.parametrize('uids', ['0 0 0 0', '77 0 77 77', '77 77 0 77', '77 77 77 0'])
def test_installer_observation_refuses_wrong_or_mixed_credentials(process, uids):
    (process[0] / 'status').write_text('Uid: ' + uids + '\n')
    assert sample(process) == (None, None)


def test_installer_observation_does_not_capture_unapproved_executable(process):
    proc, _, namespace = process
    assert observer.sample_installer(proc, 77, ['/different/uv'], namespace) == (None, None)


def test_installer_observation_does_not_capture_other_commands(process):
    (process[0] / 'cmdline').write_bytes(b'uv\0--version\0')
    assert sample(process) == (None, None)


def test_installer_observation_reports_namespace_mismatch(process):
    proc, executable, namespace = process
    row, error = observer.sample_installer(proc, 77, [str(executable)], [namespace[0], namespace[1] + 1])
    assert row is None and error['kind'] == 'identity' and error['operation'] == 'namespace'


@pytest.mark.parametrize('filename', ['status', 'stat', 'exe', 'cmdline', 'ns/pid'])
def test_installer_observation_records_reaped_process_race(process, filename):
    (process[0] / filename).unlink()
    row, error = sample(process)
    assert row is None and error['kind'] == 'race' and error['errno'] == 2


def test_installer_observation_records_permission_failure_without_a_sample(process, monkeypatch):
    def denied(_):
        raise PermissionError(13, 'test-only readlink denied')
    monkeypatch.setattr(os, 'readlink', denied)
    row, error = sample(process)
    assert row is None and error['pid'] == 123 and error['kind'] == 'permission'
    assert error['operation'] == 'executable' and error['errno'] == 13
    assert error['start_time_ticks'] == 456 and error['uid_fields'] == [77] * 4
    assert error['stable_credentials_and_start'] is True
    assert error['pid_namespace_context'] == process[2]


def test_installer_observation_rejects_pid_reuse_during_sampling(process, monkeypatch):
    values = iter([456, 457])
    monkeypatch.setattr(observer, 'process_start_time', lambda _: next(values))
    row, error = sample(process)
    assert row is None and error['kind'] == 'race' and error['operation'] == 'stable-lifetime'


def test_installer_observation_records_malformed_status(process):
    (process[0] / 'status').write_text('Uid: invalid\n')
    row, error = sample(process)
    assert row is None and error['kind'] == 'malformed'


def test_installer_observation_readiness_precedes_real_sampling_and_reports_errors(tmp_path, monkeypatch):
    directory = tmp_path / 'observer'
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(os, 'getuid', lambda: directory.stat().st_uid)
    monkeypatch.setattr(os, 'geteuid', lambda: directory.stat().st_uid)
    if directory.stat().st_uid == 0:
        with pytest.raises(AssertionError):
            observer.run_observer(directory, 0, [])
        assert not (directory / 'ready.json').exists()
        return
    (directory / 'stop').touch()
    observer.run_observer(directory, directory.stat().st_uid, [])
    ready = json.loads((directory / 'ready.json').read_bytes())
    result = json.loads((directory / 'result.json').read_bytes())
    assert ready == result['readiness']
    assert ready['observer_pid'] == os.getpid()
    assert ready['observer_uid'] == directory.stat().st_uid
    assert ready['observer_start_time_ticks'] > 0
    assert result['observations'] == result['errors'] == []


def visibility_report(process):
    row, _ = sample(process)
    row['observed_at_ns'] = 20
    error = {'pid': row['pid'], 'kind': 'permission', 'errno': 13, 'operation': 'executable',
             'start_time_ticks': row['start_time_ticks'], 'uid_fields': row['uid_fields'],
             'pid_namespace_context': row['pid_namespace'], 'stable_credentials_and_start': True,
             'visibility_at_ns': 10}
    return {'observations': [row], 'errors': [error]}


def test_installer_observation_qualifies_only_subsequently_verified_exact_lifetime_transition(process):
    report = visibility_report(process)
    assert observer.qualify_visibility_transitions(report, 77) == report['errors']


@pytest.mark.parametrize('mutation', ['reused-pid', 'uid', 'namespace', 'unstable', 'unobserved', 'earlier', 'flags'])
def test_installer_observation_refuses_unresolved_or_mismatched_visibility(process, mutation):
    report = visibility_report(process)
    error = report['errors'][0]
    if mutation == 'reused-pid':
        error['start_time_ticks'] += 1
    elif mutation == 'uid':
        error['uid_fields'] = [78] * 4
    elif mutation == 'namespace':
        error['pid_namespace'] = [0, 0]
    elif mutation == 'unstable':
        error['stable_credentials_and_start'] = False
    elif mutation == 'unobserved':
        report['observations'] = []
    elif mutation == 'earlier':
        report['observations'][0]['observed_at_ns'] = 9
    else:
        report['observations'][0]['argv'].remove('--no-build')
    with pytest.raises(AssertionError):
        observer.qualify_visibility_transitions(report, 77)
