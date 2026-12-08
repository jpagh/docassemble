"""Shared construction inputs and format-2 manifest behavior, not image proof."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from docassemble_executor.bundles import hash_project, sha256_file
from image_construction_fixture import BUILD


def manifest_generator():
    spec = importlib.util.spec_from_file_location('construction_manifest', BUILD / 'generate_manifest.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def manifest_inputs(tmp_path):
    bundles = tmp_path / 'bundles'
    for name in ('core-r1', 'runtime-r1'):
        directory = bundles / name
        directory.mkdir(parents=True)
        (directory / 'pyproject.toml').write_text('[project]\nrequires-python="==3.14.*"\ndependencies=[]\n')
        (directory / 'uv.lock').write_text('version=1\nrequires-python="==3.14.*"\n')
        (directory / 'inventory.json').write_text('{"distributions":{},"files":{}}')
    executor = tmp_path / 'executor'
    binary = subprocess.check_output(['which', 'uv'], text=True).strip()
    subprocess.run([binary, 'venv', '--python', sys.executable, str(executor)], check=True, capture_output=True)
    argv = ['generate_manifest', '--output', str(bundles / 'manifest.json'),
            '--base-image', 'example@sha256:' + 'a' * 64, '--repo-commit', 'b' * 40,
            '--uv-version', '0.12.21', '--python-version', '3.14.4',
            '--core-versions', json.dumps({name: '1.10.14' for name in ('docassemble.base', 'docassemble.demo', 'docassemble.webapp')}),
            '--bundles-dir', str(bundles), '--executor-venv', str(executor),
            '--uv-executable', binary, '--uv-binary', binary,
            '--bundle', 'core-r1', '--bundle', 'runtime-r1']
    return bundles, argv


def test_generate_manifest_explicit_two_bundle_profile_has_no_fixture_exception(monkeypatch, manifest_inputs):
    bundles, argv = manifest_inputs
    monkeypatch.setattr(sys, 'argv', argv)
    assert manifest_generator().main() == 0
    manifest = json.loads((bundles / 'manifest.json').read_bytes())
    assert manifest['format'] == 2
    assert manifest['compatible_schema_revisions'] == []
    assert manifest['bundles'] == {name: hash_project(bundles / name) for name in ('core-r1', 'runtime-r1')}
    assert set(manifest['inventories']) == {'core-r1', 'runtime-r1'}
    assert manifest['executor_inventory'] == {'distributions': {}, 'files': {}}
    assert manifest['uv_sha256'] == manifest['uv_binary_sha256'] == sha256_file(Path(argv[argv.index('--uv-binary') + 1]))
    assert manifest['identity']['python_version'] == '3.14.4'
    assert manifest['identity']['repo_commit'] == 'b' * 40


def test_generate_manifest_fixture_compatibility_is_explicit(monkeypatch, manifest_inputs):
    bundles, argv = manifest_inputs
    monkeypatch.setattr(sys, 'argv', argv + ['--compatible-schema-revision', 'fixture_advanced_revision'])
    assert manifest_generator().main() == 0
    assert json.loads((bundles / 'manifest.json').read_bytes())['compatible_schema_revisions'] == ['fixture_advanced_revision']


@pytest.mark.parametrize('fault', ['missing-bundle', 'missing-project', 'missing-lock', 'foreign-project', 'foreign-lock', 'missing-inventory', 'alias', 'duplicate', 'traversal', 'missing-core'])
def test_generate_manifest_never_omits_missing_invalid_or_aliased_material(monkeypatch, manifest_inputs, fault):
    bundles, argv = manifest_inputs
    runtime = bundles / 'runtime-r1'
    if fault == 'missing-bundle':
        argv += ['--bundle', 'missing']
    elif fault in ('missing-project', 'missing-lock', 'missing-inventory'):
        (runtime / {'missing-project': 'pyproject.toml', 'missing-lock': 'uv.lock', 'missing-inventory': 'inventory.json'}[fault]).unlink()
    elif fault in ('foreign-project', 'foreign-lock'):
        path = runtime / ('pyproject.toml' if fault == 'foreign-project' else 'uv.lock')
        path.write_text(path.read_text().replace('==3.14.*', '==3.12.*'))
    elif fault == 'alias':
        runtime.rename(bundles / 'actual-runtime')
        runtime.symlink_to(bundles / 'actual-runtime', target_is_directory=True)
    elif fault == 'duplicate':
        argv += ['--bundle', 'core-r1']
    elif fault == 'traversal':
        argv += ['--bundle', '../outside']
    elif fault == 'missing-core':
        argv[argv.index('core-r1')] = 'other-core'
    monkeypatch.setattr(sys, 'argv', argv)
    with pytest.raises((SystemExit, ValueError, FileNotFoundError)):
        manifest_generator().main()
    assert not (bundles / 'manifest.json').exists()


@pytest.mark.parametrize('server_requirements,present,success', [
    ('', '', True), ('gunicorn==23.0.0', 'gunicorn==23.0.0', True),
    ('gunicorn==23.0.0', '', False), ('gunicorn==23.0.0', 'gunicorn==22.0.0', False),
])
def test_check_server_requirements_consumes_only_explicit_project_input(tmp_path, server_requirements, present, success):
    bundles = tmp_path / 'bundles'
    for name in ('core-r1', 'runtime-r1'):
        directory = bundles / name
        directory.mkdir(parents=True)
        dependencies = [present] if present else []
        (directory / 'pyproject.toml').write_text('[project]\ndependencies=' + json.dumps(dependencies) + '\n')
    executor = tmp_path / 'executor/bin'
    executor.mkdir(parents=True)
    (executor / 'python').symlink_to(sys.executable)
    script = ('set -euo pipefail\nsource "$CONSTRUCTION"\n'
              'BUNDLE_NAMES=(core-r1 runtime-r1)\n'
              'PROTECTED_SERVER_REQUIREMENTS=(' + server_requirements + ')\n'
              'check_server_requirements\n')
    result = subprocess.run(['bash', '-c', script], capture_output=True, text=True,
                            env=dict(os.environ, CONSTRUCTION=str(BUILD / 'image-construction.sh'),
                                     BUNDLE_ROOT=str(bundles), EXECUTOR_VENV=str(executor.parent)))
    assert (result.returncode == 0) is success, result.stderr
    if not success:
        assert 'protected server requirement missing' in result.stderr
