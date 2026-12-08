"""Actual installed construction checks; injected test stimulus, not image code."""
from pathlib import Path
import importlib.metadata as metadata
import importlib.util
import json
import os
import pwd
import shutil
import sys
import sysconfig
import subprocess
from types import SimpleNamespace
import tempfile
import time
import zipfile

observer_spec = importlib.util.spec_from_file_location('installer_observation', Path(__file__).with_name('installer_observation.py'))
observer_module = importlib.util.module_from_spec(observer_spec)
observer_spec.loader.exec_module(observer_module)
namespace_identity = observer_module.namespace_identity
process_start_time = observer_module.process_start_time

from docassemble_executor.bundles import verify_bundle, verify_python_target, sha256_file
from docassemble_executor.inventory import verify_environment
from docassemble_executor.paths import ExecutorPaths
from docassemble_executor.authority import MutationLock
from docassemble_executor import uvsync
from docassemble_executor.startup import target_id


def main():
    paths = ExecutorPaths.from_env()
    manifest = json.loads(paths.manifest_file.read_bytes())
    profile = sys.argv[1]
    assert manifest['format'] == 2
    assert manifest['identity']['python_version'] == '3.14.4'
    assert manifest['identity']['uv_version'] == '0.12.21'
    assert manifest['identity']['core_versions'] == {f'docassemble.{n}': '1.10.14' for n in ('base', 'demo', 'webapp')}
    assert sys.version_info[:3] == (3, 14, 4)
    assert Path(sys.executable).resolve().is_relative_to(Path(os.environ['UV_PYTHON_INSTALL_DIR']))
    assert Path(sys.executable).resolve() == (paths.runtime_venv / 'bin/python').resolve()
    assert sha256_file(Path('/usr/local/bin/uv')) == manifest['uv_sha256']
    assert sha256_file(Path('/usr/local/libexec/uv-pinned')) == manifest['uv_binary_sha256']
    for name in manifest['bundles']:
        bundle = paths.bundles_dir / name
        assert verify_python_target(bundle / 'pyproject.toml', bundle / 'uv.lock')
        assert verify_bundle(bundle, manifest, name)[0]
    executor = Path('/usr/share/docassemble/executor-venv')
    assert verify_environment(executor, manifest['executor_inventory']['distributions'], manifest['executor_inventory']['files']).ok
    expected = manifest['inventories']['runtime-r1']
    assert verify_environment(paths.runtime_venv, expected['distributions'], expected['files']).ok
    results = {'profile': profile, 'target_id': target_id(manifest), 'identity': manifest['identity'],
               'bundles': manifest['bundles'], 'initial_inventory': expected['distributions']}
    if profile == 'fixture':
        assert manifest['compatible_schema_revisions'] == ['fixture_advanced_revision']
        assert 'docassemble-sentinel-fixture' in expected['distributions']
        print(json.dumps(results, sort_keys=True))
        return
    assert profile == 'clean'
    assert set(manifest['bundles']) == {'core-r1', 'runtime-r1'}
    assert manifest['compatible_schema_revisions'] == []
    assert manifest['inventories']['core-r1'] == expected
    assert manifest['bundles']['core-r1'] == manifest['bundles']['runtime-r1']
    assert not {'pytest', 'flask', 'alembic', 'gunicorn'} & set(manifest['executor_inventory']['distributions'])
    assert not {'docassemble-sentinel-fixture', 'sentinel-preloaded-fixture', 'slowfixture', 'gunicorn', 'pytest'} & set(expected['distributions'])
    for name in ('fixture_cli', 'fixture_boot', 'fixture_sync', 'resumption_capture', 'resumption_sources', 'resumption_authorization'):
        assert importlib.util.find_spec('docassemble_executor.' + name) is None
    from docassemble_executor import controller, cli
    assert Path(controller.__file__).is_relative_to(Path(sysconfig.get_path('purelib')))
    assert not json.loads(metadata.distribution('docassemble-executor').read_text('direct_url.json')).get('dir_info', {}).get('editable', False)
    for forbidden in ('/opt/docassemble-fixture', '/opt/da-proof-sources', '/opt/docassemble-control-resumption',
                      '/usr/share/docassemble/config/config.yml'):
        assert not Path(forbidden).exists(), forbidden
    for marker in ('desired.json', 'applied.json', 'initialized.json', 'lifecycle.json', 'admission.json'):
        assert not (paths.state_dir / marker).exists(), marker
    for args in (['init-db'], ['apply-runtime', '--revision', 'r1', '--fault-after-seconds', '1']):
        try:
            cli.build_parser().parse_args(args)
        except SystemExit as refused:
            assert refused.code == 2
        else:
            raise AssertionError('fixture CLI control installed')
    core = paths.bundles_dir / 'core-r1'
    for project in ('docassemble_base', 'docassemble_demo', 'docassemble_webapp'):
        wheel = next((core / 'wheels').glob(project + '-*.whl'))
        source = Path('/opt/da-sources') / project
        staged = core / 'sources' / project
        with zipfile.ZipFile(wheel) as archive:
            assert not any('fixture_advanced_revision' in n or 'fixture_managed_baseline' in n for n in archive.namelist())
            for path in (source / 'docassemble').rglob('*.py'):
                relative = path.relative_to(source).as_posix()
                assert (staged / relative).read_bytes() == path.read_bytes(), relative
                assert archive.read(relative) == path.read_bytes(), relative
    # Real refusals precede uv consumption; test files are external stimulus.
    checks = {}
    for fault in ('missing-wheel', 'tampered-wheel', 'foreign-lock'):
        trial = Path('/var/lib/docassemble-build') / fault
        shutil.copytree(core, trial)
        wheel = next((trial / 'wheels').glob('docassemble_base-*.whl'))
        if fault == 'missing-wheel':
            wheel.unlink()
        elif fault == 'tampered-wheel':
            wheel.write_bytes(wheel.read_bytes() + b'tamper')
        else:
            lock = trial / 'uv.lock'
            lock.write_text(lock.read_text().replace('==3.14.*', '==3.12.*'))
            assert not verify_python_target(trial / 'pyproject.toml', lock)
            result = uvsync.sync_frozen(trial, paths.runtime_venv, paths.uv_binary, paths.cache_dir)
            assert not result.ok and result.returncode is None
        assert not verify_bundle(trial, manifest, 'core-r1')[0]
        checks[fault] = 'refused'
        shutil.rmtree(trial)
    foreign = json.loads(json.dumps(manifest))
    foreign['identity']['repo_commit'] = 'foreign-source-target'
    assert target_id(foreign) != target_id(manifest)
    # A target-bound initialization receipt cannot validate a foreign manifest.
    from docassemble_executor.startup import load_initialization, InitializationMigrationError
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    receipt = {'format': 1, 'target_id': target_id(manifest), 'revision': 'r1',
               'bundle_hash': manifest['bundles']['runtime-r1'], 'verified_at': 'external-test-stimulus'}
    (paths.state_dir / 'initialized.json').write_text(json.dumps(receipt))
    context = SimpleNamespace(paths=paths, manifest=manifest)
    assert load_initialization(context) == receipt
    receipt['target_id'] = target_id(foreign)
    (paths.state_dir / 'initialized.json').write_text(json.dumps(receipt))
    try:
        load_initialization(context)
    except InitializationMigrationError:
        checks['foreign-target'] = 'refused'
    else:
        raise AssertionError('foreign target accepted')
    (paths.state_dir / 'initialized.json').unlink()
    # Missing runtime/cache must not break protected executor imports/CLI.
    # Preserve only the established mutable directory ownership anchor.
    # Every runtime file/package/interpreter and the complete cache are removed.
    for child in paths.runtime_venv.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
    assert not list(paths.runtime_venv.iterdir())
    shutil.rmtree(paths.cache_dir)
    assert cli.build_parser().parse_args(['status']).command == 'status'
    fresh_executor = subprocess.run([str(executor / 'bin/python'), '-I', '-B', '-m',
                                     'docassemble_executor.cli', '--help'], capture_output=True, text=True, timeout=30)
    assert fresh_executor.returncode == 0, fresh_executor.stderr
    account = pwd.getpwnam('da-environment')
    observer_directory = Path(tempfile.mkdtemp(prefix='installer-observation-', dir='/proof'))
    observer_directory.chmod(0o700)
    os.chown(observer_directory, account.pw_uid, account.pw_gid)
    observer = subprocess.Popen(['runuser', '-u', 'da-environment', '--', str(executor / 'bin/python'),
                                 '-I', '-B', str(Path(__file__).with_name('installer_observation.py')),
                                 str(observer_directory), str(account.pw_uid),
                                 json.dumps(['/usr/local/bin/uv', '/usr/local/libexec/uv-pinned'])],
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    before = manifest['bundles']['core-r1']
    try:
        deadline = time.monotonic() + 30
        while not (observer_directory / 'ready.json').exists():
            assert observer.poll() is None, 'same-UID observer exited before readiness'
            assert time.monotonic() < deadline, 'same-UID observer readiness timeout'
            time.sleep(0.005)
        readiness = json.loads((observer_directory / 'ready.json').read_bytes())
        assert readiness['observer_uid'] == account.pw_uid != 0
        assert readiness['observer_start_time_ticks'] == process_start_time(Path('/proc') / str(readiness['observer_pid']))
        assert readiness['pid_namespace'] == namespace_identity(Path('/proc/self/ns/pid'))
        with MutationLock(paths.state_dir):
            paths.ensure_directories()
            synchronized = uvsync.sync_frozen(core, paths.runtime_venv, paths.uv_binary, paths.cache_dir)
        assert synchronized.ok, synchronized.describe()
    finally:
        (observer_directory / 'stop').touch()
        stdout, stderr = observer.communicate(timeout=30)
        assert observer.returncode == 0, {'exit': observer.returncode, 'stdout': stdout, 'stderr': stderr}
    observation = json.loads((observer_directory / 'result.json').read_bytes())
    Path('/proof/installer-observation-report.json').write_text(json.dumps(observation))
    transitions = observer_module.qualify_visibility_transitions(observation, account.pw_uid)
    seen = observation['observations']
    assert seen and all(row['uid'] == pwd.getpwnam('da-environment').pw_uid != 0 for row in seen), seen
    assert all('--frozen' in row['argv'] and '--no-build' in row['argv'] for row in seen)
    assert all(row['pid_namespace'] == readiness['pid_namespace'] for row in seen)
    assert verify_bundle(core, manifest, 'core-r1')[0] and manifest['bundles']['core-r1'] == before
    checked = verify_environment(paths.runtime_venv, expected['distributions'], expected['files'])
    assert checked.ok, checked
    results.update(refusals=checks, frozen_reconstruction=synchronized.command,
                   actual_installer_samples=seen, installer_observation=observation,
                   verified_visibility_transitions=transitions,
                   executor_survived_missing_runtime=True,
                   damage="all runtime contents and complete cache removed; mutable ownership anchor retained")
    print(json.dumps(results, sort_keys=True))


if __name__ == '__main__':
    main()
