"""Real fixture YAML and complete-backup policy for runner-only control setup."""
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from docassemble_executor.checkpoints import capture, require_complete_backup
from docassemble_executor.config import load_config
from docassemble_executor.managed_backup import ManagedBackupError
from docassemble_executor.paths import ExecutorPaths
from playground_overlay_fixture import ROOT
from test_playground_proof_timing import source_module


@pytest.fixture
def control_configuration(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment'))
    runner = source_module(ROOT / 'uv-experiment/run-playground-install-proof.py')
    renderer = source_module(ROOT / 'uv-experiment/fixture/config/render_config.py')
    config_file = tmp_path / 'config.yml'
    assert renderer.main(['render_config.py', str(ROOT / 'Docker/config/config.yml.dist'),
                          str(ROOT / 'uv-experiment/fixture/config/config-extras.yml'), str(config_file)]) == 0
    monkeypatch.setenv('DA_CONFIG_FILE', str(config_file))
    monkeypatch.setenv('DA_ROOT', str(tmp_path / 'app'))
    monkeypatch.setenv('DA_MANAGED_STATE_DIR', str(tmp_path / 'state'))
    descriptor = tmp_path / 'qualified-image/baseline.json'
    monkeypatch.setenv('DA_QUALIFIED_IMAGE_BASELINE', str(descriptor))
    monkeypatch.setenv('DA_DURABLE_WORK_STORE', str(tmp_path / 'qualified-retained'))
    monkeypatch.delenv('ENVIRONMENT_TAKES_PRECEDENCE', raising=False)
    for variable in ('DBBACKUP', 'DABACKUPDAYS', 'DAREADONLYFILESYSTEM'):
        monkeypatch.delenv(variable, raising=False)
    return runner, config_file, descriptor


def configure(runner):
    # Execute the exact mounted setup command; neither parser nor policy is mocked.
    return subprocess.run([sys.executable, '-B', '-c', runner.CONTROL_BACKUP_CONFIGURATION],
                          capture_output=True, text=True, timeout=15)


def test_control_configuration_real_fixture_default_refuses_and_explicit_setup_accepts(control_configuration):
    runner, config_file, _ = control_configuration
    original = load_config(config_file)
    assert original['db']['backup'] is False
    assert original['backup days'] == 14
    assert original.get('backup file storage', True) is True
    assert original.get('read only file system', False) is False
    assert original['s3']['enable'] is False and original['azure']['enable'] is False
    with pytest.raises(ManagedBackupError, match='complete backups disabled'):
        require_complete_backup({}, original)
    result = configure(runner)
    assert result.returncode == 0, result.stderr
    configured = load_config(config_file)
    expected = dict(original, **{'backup days': 14, 'backup file storage': True, 'read only file system': False})
    expected['db'] = dict(original['db'], backup=True)
    assert configured == expected
    assert config_file.stat().st_uid == os.geteuid()
    before = config_file.read_bytes()
    require_complete_backup({}, configured)
    assert config_file.read_bytes() == before  # Policy checks never provision config.


@pytest.mark.parametrize('disabled', ['days', 'files', 'db', 'readonly'])
def test_control_configuration_explicitly_sets_every_complete_backup_condition(control_configuration, disabled):
    runner, config_file, _ = control_configuration
    config = load_config(config_file)
    if disabled == 'db':
        config['db']['backup'] = False
    else:
        key, value = {'days': ('backup days', 0), 'files': ('backup file storage', False),
                      'readonly': ('read only file system', True)}[disabled]
        config[key] = value
    config_file.write_text(yaml.safe_dump(config))
    with pytest.raises(ManagedBackupError, match='complete backups disabled'):
        require_complete_backup({}, load_config(config_file))
    result = configure(runner)
    assert result.returncode == 0, result.stderr
    require_complete_backup({}, load_config(config_file))


@pytest.mark.parametrize('disabled', ['days', 'files', 'db', 'readonly'])
def test_control_configuration_false_yaml_cannot_be_overridden_by_enabled_capture_inputs(control_configuration, disabled):
    runner, config_file, _ = control_configuration
    result = configure(runner)
    assert result.returncode == 0, result.stderr
    config = load_config(config_file)
    if disabled == 'db':
        config['db']['backup'] = False
    else:
        key, value = {'days': ('backup days', 0), 'files': ('backup file storage', False),
                      'readonly': ('read only file system', True)}[disabled]
        config[key] = value
    config_file.write_text(yaml.safe_dump(config))
    before = config_file.read_bytes()
    enabled_inputs = {'DABACKUPDAYS': '14', 'BACKUPFILESTORAGE': 'true', 'DBBACKUP': 'true',
                      'DAREADONLYFILESYSTEM': 'false'}
    with pytest.raises(ManagedBackupError, match='complete backups disabled'):
        require_complete_backup(enabled_inputs, load_config(config_file))
    assert config_file.read_bytes() == before


@pytest.mark.parametrize('inputs', [{'DABACKUPDAYS': '0'}, {'BACKUPFILESTORAGE': 'false'},
                                  {'DBBACKUP': 'false'}, {'DAREADONLYFILESYSTEM': 'true'}])
def test_control_configuration_complete_yaml_does_not_bypass_disabled_capture_inputs(control_configuration, inputs):
    runner, config_file, _ = control_configuration
    result = configure(runner)
    assert result.returncode == 0, result.stderr
    with pytest.raises(ManagedBackupError, match='complete backups disabled'):
        require_complete_backup(inputs, load_config(config_file))


@pytest.mark.parametrize('provider', ['s3', 'azure'])
def test_control_configuration_refuses_live_cloud_instead_of_faking_local_capture(control_configuration, provider):
    runner, config_file, _ = control_configuration
    config = load_config(config_file)
    config[provider] = ({'bucket': 'live-bucket'} if provider == 's3' else
                        {'container': 'live-container', 'account name': 'live-account'})
    config_file.write_text(yaml.safe_dump(config))
    before = config_file.read_bytes()
    result = configure(runner)
    assert result.returncode != 0 and 'cloud checkpoint configuration mismatch' in result.stderr
    assert config_file.read_bytes() == before


def test_control_configuration_refuses_setup_after_image_qualification(control_configuration):
    runner, config_file, descriptor = control_configuration
    descriptor.parent.mkdir()
    descriptor.write_text('{}')
    before = config_file.read_bytes()
    result = configure(runner)
    assert result.returncode != 0 and 'before image qualification' in result.stderr
    assert config_file.read_bytes() == before


@pytest.mark.parametrize('variable,value', [('DBBACKUP', 'false'), ('DABACKUPDAYS', '0'),
                                           ('DAREADONLYFILESYSTEM', 'true')])
def test_control_configuration_rereads_real_environment_precedence_and_refuses_disabled_policy(
        control_configuration, monkeypatch, variable, value):
    runner, config_file, _ = control_configuration
    result = configure(runner)
    assert result.returncode == 0, result.stderr
    monkeypatch.setenv('ENVIRONMENT_TAKES_PRECEDENCE', 'true')
    monkeypatch.setenv(variable, value)
    with pytest.raises(ManagedBackupError, match='complete backups disabled'):
        require_complete_backup({}, load_config(config_file))
    # Even explicit YAML provisioning cannot certify a disabled effective config.
    result = configure(runner)
    assert result.returncode != 0 and 'complete backups disabled' in result.stderr


def test_control_configuration_default_disabled_actual_capture_refuses_before_backup_work(control_configuration):
    from types import SimpleNamespace
    import uuid
    _, config_file, _ = control_configuration
    paths = ExecutorPaths.from_env()
    claim = SimpleNamespace(attempt_id=str(uuid.uuid4()))
    before = config_file.read_bytes()
    with pytest.raises(ManagedBackupError, match='complete backups disabled'):
        capture(None, paths, claim, store=Path('/not-used'), baseline=Path('/not-used'),
                inputs={}, artifact_roots=[])
    assert config_file.read_bytes() == before
    assert not (paths.da_root / 'backup').exists()
    import json
    status = json.loads((paths.state_dir / 'checkpoints' / (claim.attempt_id + '.json')).read_text())
    assert status['state'] == 'failed-incomplete' and status['complete'] is False
