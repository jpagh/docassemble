"""Playground harness exclusion, bounded drain, real holder and checkpoint regressions."""
import ast
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest
from playground_overlay_fixture import ROOT, load
from test_playground_qualified_coexistence import functions

HELPER = ROOT / 'uv-experiment/preparation/playground_runtime_quiescence.py'
PROOF = ROOT / 'uv-experiment/preparation/playground_install_proof.py'


def helper():
    return load('playground_quiescence_test', HELPER)


@pytest.mark.parametrize('command,role', [
    ('authority.py 4 graceful python worker_runtime.py --kind normal SECRET', 'celery'),
    ('authority.py 4 graceful python worker_runtime.py --kind single SECRET', 'celerysingle'),
    ('authority.py 4 graceful python service_runtime.py --kind conversion SECRET', 'conversion'),
    ('authority.py 4 graceful python service_runtime.py --kind nltk SECRET', 'nltk'),
    ('authority.py 4 graceful python service_runtime.py --kind websockets SECRET', 'websockets'),
    ('python watchdog_runtime.py SECRET', 'watchdog'),
    ('gunicorn docassemble_executor.web_runtime:application SECRET', 'web'),
    ('cli run-durable-work --kind preparation SECRET', 'durable-preparation'),
    ('cli run-durable-work --kind installation SECRET', 'durable-installation'),
    ('unknown SECRET', 'unknown-runtime-holder'),
])
def test_lock_diagnostic_names_guardian_payload_role_without_echoing_arguments(command, role):
    assert helper().process_role(command) == role


def test_lock_holders_observes_actual_child_flock_and_excludes_unlocked_open_fd(tmp_path, monkeypatch):
    module = helper()
    locked = tmp_path / 'runtime.lock'
    locked.touch()
    unlocked = locked.open('a')
    code = 'import fcntl,sys,time; f=open(sys.argv[1],"a"); fcntl.flock(f,fcntl.LOCK_SH); print("READY",flush=True); time.sleep(30)'
    child = subprocess.Popen([sys.executable, '-c', code, str(locked), 'service_runtime.py', '--kind', 'conversion', 'SECRET'],
                             stdout=subprocess.PIPE, text=True)
    try:
        import select
        assert select.select([child.stdout], [], [], 5)[0] and child.stdout.readline().strip() == 'READY'
        holders = module.lock_holders(tmp_path)
        observed = next(row for row in holders if row['pid'] == child.pid)
        assert observed['role'] == 'conversion' and observed['locks'] == ['runtime.lock']
        assert observed['wchan'] and 'SECRET' not in json.dumps(holders)
        assert not any(row['pid'] == __import__('os').getpid() for row in holders)
        # An actual shared child lease still refuses the harness's exclusive
        # acquisition, even if Supervisor claims all wrappers have stopped.
        monkeypatch.delenv('DA_DURABLE_WORK_STORE', raising=False)
        admission = SimpleNamespace(close=lambda *args, **kwargs: None, drain=lambda _: True)
        monkeypatch.setattr(module, 'Admission', lambda _: admission)
        monkeypatch.setattr(module, 'drain_web', lambda *args, **kwargs: True)
        monkeypatch.setattr(module, 'stop_programs', lambda *args: None)
        monkeypatch.setattr(module.subprocess, 'run', lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, 'native diagnostic', ''))
        with pytest.raises(RuntimeError, match=str(child.pid) + '/conversion') as error:
            with module.exclusive_runtime(SimpleNamespace(state_dir=tmp_path), tmp_path, 'native-survivor', timeout=0.1):
                pytest.fail('surviving child cannot grant exclusive runtime authority')
        print(str(error.value))
        report = json.loads((tmp_path / 'native-survivor-lock-holders.json').read_text())
        assert any(row['pid'] == child.pid and row['role'] == 'conversion' for row in report['holders'])
    finally:
        unlocked.close()
        child.terminate()
        child.wait(timeout=5)
    assert module.lock_holders(tmp_path) == []


@pytest.mark.parametrize('failure', ['none', 'accepted', 'web', 'runtime', 'supervisor-stop', 'supervisor-status'])
def test_exclusive_runtime_drains_all_roles_stops_wrappers_and_keeps_exclusive_authority(tmp_path, monkeypatch, failure):
    module = helper()
    monkeypatch.delenv('DA_DURABLE_WORK_STORE', raising=False)
    clock, events = SimpleNamespace(now=0.0), []
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(module.time, 'sleep', lambda delay: setattr(clock, 'now', clock.now + delay))
    class Admission:
        def __init__(self, _):
            pass
        def close(self, stage, mode):
            events.append(mode)
        def drain(self, timeout):
            events.append('accepted-drain')
            return failure != 'accepted'
    class Lock:
        def __init__(self, state_dir, shared=False):
            assert shared is False
        def __enter__(self):
            events.append('exclusive')
            if failure == 'runtime':
                raise BlockingIOError(11, 'busy')
        def __exit__(self, *args):
            events.append('release')
    monkeypatch.setattr(module, 'Admission', Admission)
    monkeypatch.setattr(module, 'RuntimeLock', Lock)
    def drain_web(paths, timeout):
        events.append('web-drain')
        return failure != 'web'
    monkeypatch.setattr(module, 'drain_web', drain_web)
    holders = [{'pid': 321, 'role': 'conversion', 'locks': ['runtime.lock'], 'wchan': 'do_wait'}]
    monkeypatch.setattr(module, 'lock_holders', lambda _: holders)
    def run(argv, **kwargs):
        assert 0 < kwargs['timeout'] <= 15
        if 'supervisorctl' in argv[0]:
            kind = argv[3]
            events.append(kind)
            if failure == 'supervisor-' + kind:
                clock.now += kwargs['timeout']
                raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
            assert tuple(argv[4:]) == module.RUNTIME_PROGRAMS
            return subprocess.CompletedProcess(argv, 0, '\n'.join(name + ' STOPPED' for name in argv[4:]), '')
        return subprocess.CompletedProcess(argv, 0, 'bounded diagnostic', '')
    monkeypatch.setattr(module.subprocess, 'run', run)
    paths = SimpleNamespace(state_dir=tmp_path, run_dir=tmp_path)
    if failure == 'none':
        with module.exclusive_runtime(paths, tmp_path, 'restart', timeout=0.2):
            events.append('capture')
        assert events == ['draining', 'accepted-drain', 'web-drain', 'stop', 'status', 'exclusive', 'mutating', 'capture', 'release']
    else:
        with pytest.raises(RuntimeError, match='321/conversion') as error:
            with module.exclusive_runtime(paths, tmp_path, 'restart', timeout=0.2):
                pytest.fail('capture cannot run without exclusion')
        assert 'BlockingIOError' not in str(error.value)
        assert clock.now <= 0.2
        assert 'mutating' not in events and 'release' not in events
        assert {'restart-lock-holders.json', 'restart-procs.log', 'restart-sockets.log'} <= {path.name for path in tmp_path.iterdir()} or failure.startswith('supervisor')
        assert not any('kill' in event for event in events)


@pytest.mark.parametrize('initial', ['STOPPED', 'RUNNING'])
def test_initial_control_explicitly_stops_durable_programs_even_when_already_stopped(tmp_path, monkeypatch, initial):
    module = helper()
    monkeypatch.setenv('DA_DURABLE_WORK_STORE', '/retained')
    calls = []
    monkeypatch.setattr(module, 'diagnostics', lambda *args: {})
    def supervisor(paths, arguments, deadline):
        calls.append(arguments)
        output = '\n'.join(name + ' STOPPED' for name in module.DURABLE_PROGRAMS)
        return subprocess.CompletedProcess(arguments, 1 if initial == 'STOPPED' else 0, output, '')
    monkeypatch.setattr(module, 'supervisor', supervisor)
    module.stop_durable_programs(SimpleNamespace(state_dir=tmp_path), tmp_path, 'control')
    assert calls == [['stop', *module.DURABLE_PROGRAMS], ['status', *module.DURABLE_PROGRAMS]]


@pytest.mark.parametrize('state', ['RUNNING', 'STOPPING', 'EXITED', 'missing'])
def test_durable_survivor_or_missing_status_is_not_stopped_and_wait_is_bounded(tmp_path, monkeypatch, state):
    module = helper()
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(module.time, 'sleep', lambda delay: setattr(clock, 'now', clock.now + delay))
    def supervisor(paths, arguments, deadline):
        if clock.now >= deadline:
            raise TimeoutError('deadline')
        return subprocess.CompletedProcess(arguments, 0, '' if state == 'missing' else 'durable-preparation ' + state, '')
    monkeypatch.setattr(module, 'supervisor', supervisor)
    monkeypatch.setattr(module, 'diagnostics', lambda *args: {'holders': [{'pid': 456, 'role': 'durable-preparation', 'locks': ['mutation.lock']}]})
    with pytest.raises(RuntimeError, match='456/durable-preparation'):
        module.stop_programs(None, tmp_path, 'control', module.DURABLE_PROGRAMS, 0.2)
    assert clock.now == 0.2


def qualified_checkpoint(tmp_path, monkeypatch, manifest='managed', mutation='none'):
    import os
    import uuid
    from contextlib import nullcontext

    from docassemble_executor import checkpoints
    from docassemble_executor.managed_backup import ObjectCopy

    site = tmp_path / 'renamed-overlay-root'
    paths = SimpleNamespace(da_root=tmp_path / 'app', state_dir=tmp_path / 'state')
    paths.config_file = paths.da_root / 'config/config.yml'
    paths.config_file.parent.mkdir(parents=True)
    paths.config_file.write_text('{}')
    (paths.da_root / 'files').mkdir()
    (paths.da_root / 'files/upload').write_text('user upload')
    store, baseline = tmp_path / 'retained', tmp_path / 'baseline.json'
    digest = 'd' * 64
    retained = store / digest
    (retained / 'wheelhouse').mkdir(parents=True)
    inventory = retained / 'inventory.json'
    inventory.write_text('{"docassemble-scratch26": {"version": "1"}}')
    wheel = retained / 'wheelhouse/docassemble_scratch26-1-py3-none-any.whl'
    wheel.write_bytes(b'managed Scratch26 wheel')
    if mutation == 'managed-bundle':
        inventory.unlink()
    elif mutation == 'managed-wheel':
        wheel.unlink()
    overlay = site / 'packages/random.py'
    overlay.parent.mkdir(parents=True)
    overlay.write_text('scratch overlay')
    for key in ('DA_MANAGED_ARTIFACT_ROOT', 'DA_EXECUTOR_ARTIFACT_ROOT'):
        monkeypatch.setenv(key, str(tmp_path / key))

    def contaminate(document, copied):
        if mutation == 'overlay-name':
            copied.file(overlay, 'docassemble_qualified26-1.whl')
        elif mutation == 'overlay-root':
            copied.file(overlay, 'innocent-name.py')
        elif mutation == 'overlay-directory':
            copied.directory(site)
        elif mutation == 'site-in-json':
            document['unexpected'] = 'playground-site'

    # Use the real top-level capture and its ObjectCopy. Only SQL dump creation
    # and DB-backed managed verification are doubles; managed objects use the
    # producer's separate ObjectCopy/database.managed/manifest.json layout.
    def create_backup(engine, dump, supplied_paths, **kwargs):
        assert supplied_paths is paths and kwargs['checkpoint_only'] is True
        dump.write_bytes(b'native SQL dump stand-in')
        directory = Path(str(dump) + '.managed')
        copied = ObjectCopy(directory)
        copied.tree(retained, 'retained/' + digest)
        document = {'format': 1, 'checkpoint_only': True, 'managed_objects_complete': True,
                    'dump_sha256': checkpoints._sha(dump), 'desired_revision_id': 'revision',
                    'files': copied.files, 'directories': copied.directories}
        if manifest == 'managed':
            contaminate(document, copied)
        (directory / 'manifest.json').write_text(json.dumps(document))
        return document

    verified_managed = []
    def verify_backup(dump, directory, prefix):
        assert dump == directory.parent / 'database' and directory.name == 'database.managed' and prefix == 'proof_'
        document = json.loads((directory / 'manifest.json').read_text())
        assert document['dump_sha256'] == checkpoints._sha(dump)
        assert set(document['files']) == {p.relative_to(directory / 'objects').as_posix()
                                         for p in (directory / 'objects').rglob('*') if p.is_file()}
        assert all(checkpoints._sha(directory / 'objects' / name) == row['sha256'] for name, row in document['files'].items())
        verified_managed.append(directory)
        return document

    monkeypatch.setattr(checkpoints, 'create_backup', create_backup)
    monkeypatch.setattr(checkpoints, 'verify_backup', verify_backup)
    monkeypatch.setattr(checkpoints, 'load_config', lambda _: {'uploads': str(paths.da_root / 'files')})
    monkeypatch.setattr(checkpoints, 'read_database_revision', lambda _: 'native-schema')
    verified_checkpoint = []
    def verify_checkpoint(directory, prefix):
        if manifest == 'checkpoint' and mutation != 'none':
            document = json.loads((directory / 'checkpoint.json').read_text())
            copied = ObjectCopy(directory)
            contaminate(document, copied)
            document['files'].update(copied.files)
            document['directories'].update(copied.directories)
            (directory / 'checkpoint.json').write_text(json.dumps(document))
        document = checkpoints.verify_checkpoint(directory, prefix)
        assert set(document['files']) >= {'config/config.yml', 'files/upload'}
        assert not any(name.startswith('retained/') for name in document['files'])
        verified_checkpoint.append(directory)
        return document

    connection = SimpleNamespace(execute=lambda _: SimpleNamespace(mappings=lambda: SimpleNamespace(
        one=lambda: {'desired_revision_id': 'revision'})))
    engine = SimpleNamespace(connect=lambda: nullcontext(connection))
    service = SimpleNamespace(engine=engine, tables={'environment_state': 'state'}, prefix='proof_')
    saved, events = {}, []
    from contextlib import ExitStack
    def mutation_lock(state_dir, *, wait_seconds):
        assert state_dir is paths.state_dir and wait_seconds == 60
        return nullcontext()
    proof = functions('assert_checkpoint_overlay_exclusion', 'qualified_checkpoint', 'timed', 'breadcrumb',
                      TIMING=None, nullcontext=nullcontext, ExitStack=ExitStack,
                      json=json, Path=Path, SITE=site, ROOT=tmp_path, STORE=store, DESCRIPTOR=baseline,
                      uuid=uuid, os=os, SimpleNamespace=SimpleNamespace, select=lambda table: table,
                      snapshot=lambda *args: {'inventory': {'docassemble-scratch26': '1'}},
                      MutationLock=mutation_lock, exclusive_runtime=lambda *args: nullcontext(),
                      capture=checkpoints.capture, verify_checkpoint=verify_checkpoint, verify_backup=verify_backup,
                      save=lambda name, data: saved.update({name: data}),
                      restore_runtime=lambda *args: events.append('restore'), health=lambda _: events.append('health'),
                      assert_control_graph=lambda *args: events.append('authority'))
    def run():
        proof.qualified_checkpoint(engine, 'proof_', paths, service, None, {'digest': digest}, {'applied': {'revision_id': 'revision', 'request_id': 'request'}}, None)
    return SimpleNamespace(run=run, namespace=proof.qualified_checkpoint.__globals__, paths=paths,
                           verified_checkpoint=verified_checkpoint, verified_managed=verified_managed,
                           saved=saved, events=events)


@pytest.mark.parametrize('manifest,mutation', [
    ('managed', 'none'),
    *[(manifest, mutation) for manifest in ('checkpoint', 'managed')
      for mutation in ('overlay-name', 'overlay-root', 'overlay-directory', 'site-in-json')],
    ('managed', 'managed-bundle'), ('managed', 'managed-wheel'),
])
def test_qualified_checkpoint_reads_both_producer_manifests_and_retains_managed_scratch(tmp_path, monkeypatch, manifest, mutation):
    checkpoint = qualified_checkpoint(tmp_path, monkeypatch, manifest, mutation)
    if mutation == 'none':
        checkpoint.run()
        directory, = checkpoint.verified_checkpoint
        assert checkpoint.verified_managed == [directory / 'database.managed'] * 3  # capture, top-level verify, explicit managed read
        assert checkpoint.saved == {
            'checkpoint-objects.json': json.loads((directory / 'checkpoint.json').read_text())['files'],
            'checkpoint-managed-objects.json': json.loads((directory / 'database.managed/manifest.json').read_text())['files'],
        }
        assert checkpoint.events == ['authority', 'restore', 'health']
    else:
        with pytest.raises(AssertionError):
            checkpoint.run()
        assert checkpoint.events == ['authority'] and checkpoint.saved == {}


def child_message(child, expected):
    import select
    assert select.select([child.stdout], [], [], 5)[0], 'mutation holder acknowledgement timed out'
    assert child.stdout.readline().strip() == expected


@pytest.fixture
def mutation_lock_holder(tmp_path):
    state_dir = tmp_path / 'state'
    state_dir.mkdir()
    child = subprocess.Popen([sys.executable, '-c', '''
import sys
from pathlib import Path
from docassemble_executor.authority import MutationLock
with MutationLock(Path(sys.argv[1])):
    print('READY', flush=True)
    assert sys.stdin.readline().strip() == 'RELEASE'
print('RELEASED', flush=True)
''', str(state_dir)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        child_message(child, 'READY')
        yield child
    finally:
        if child.poll() is None:
            child.terminate()
        child.wait(timeout=5)
        child.stdin.close()
        child.stdout.close()


def test_qualified_checkpoint_waits_for_transient_mutation_contention_before_drain(tmp_path, monkeypatch, mutation_lock_holder):
    from contextlib import contextmanager
    from docassemble_executor import authority

    checkpoint = qualified_checkpoint(tmp_path, monkeypatch)
    locks, events, runtime_locks = [], [], []
    def mutation_lock(state_dir, wait_seconds=0):
        lock = authority.MutationLock(state_dir, wait_seconds=wait_seconds)
        locks.append(lock)
        return lock
    monkeypatch.setitem(checkpoint.namespace, 'MutationLock', mutation_lock)
    def retry_sleep(delay):
        assert delay == 0.02 and events == [] and checkpoint.events == []
        assert not (checkpoint.paths.state_dir / 'runtime.lock').exists()
        assert not (checkpoint.paths.state_dir / 'traffic.lock').exists()
        with pytest.raises(RuntimeError, match='exclusive mutation authority'):
            authority.mutation_fd()
        events.append('wait')
        mutation_lock_holder.stdin.write('RELEASE\n')
        mutation_lock_holder.stdin.flush()
        child_message(mutation_lock_holder, 'RELEASED')
        assert mutation_lock_holder.wait(timeout=5) == 0
    monkeypatch.setattr(authority, 'time', SimpleNamespace(monotonic=lambda: 0.0, sleep=retry_sleep))
    def assert_mutation_held():
        assert authority.mutation_fd() == locks[0].fd
        with pytest.raises(authority.MutationLockBusy), authority.MutationLock(checkpoint.paths.state_dir):
            pytest.fail('checkpoint must retain mutation authority')
    @contextmanager
    def exclusive_runtime(paths, *args):
        assert_mutation_held()
        events.append('drain')
        lock = authority.RuntimeLock(paths.state_dir)
        runtime_locks.append(lock)
        with lock:
            events.append('exclusive')
            yield
        events.append('runtime-release')
    monkeypatch.setitem(checkpoint.namespace, 'exclusive_runtime', exclusive_runtime)
    capture = checkpoint.namespace['capture']
    def capture_inside_exclusion(*args, **kwargs):
        assert_mutation_held()
        with pytest.raises(BlockingIOError), authority.RuntimeLock(checkpoint.paths.state_dir, shared=True):
            pytest.fail('capture must run inside runtime exclusion')
        events.append('capture')
        return capture(*args, **kwargs)
    monkeypatch.setitem(checkpoint.namespace, 'capture', capture_inside_exclusion)
    restore = checkpoint.namespace['restore_runtime']
    def restore_under_mutation(*args):
        assert_mutation_held()
        with authority.RuntimeLock(checkpoint.paths.state_dir):
            pass
        events.append('restore')
        restore(*args)
    monkeypatch.setitem(checkpoint.namespace, 'restore_runtime', restore_under_mutation)
    checkpoint.run()
    assert events == ['wait', 'drain', 'exclusive', 'capture', 'runtime-release', 'restore']
    assert checkpoint.events == ['authority', 'restore', 'health']
    directory, = checkpoint.verified_checkpoint
    assert checkpoint.verified_managed == [directory / 'database.managed'] * 3
    assert set(checkpoint.saved) == {'checkpoint-objects.json', 'checkpoint-managed-objects.json'}
    assert len(locks) == 1 and locks[0].wait_seconds == 60 and locks[0].handle is None
    assert runtime_locks[0].handle.closed
    with pytest.raises(RuntimeError, match='exclusive mutation authority'):
        authority.mutation_fd()
    with authority.MutationLock(checkpoint.paths.state_dir), authority.RuntimeLock(checkpoint.paths.state_dir):
        pass


def test_qualified_checkpoint_persistent_mutation_contention_is_bounded_and_fail_closed(tmp_path, monkeypatch, mutation_lock_holder):
    from docassemble_executor import authority

    checkpoint = qualified_checkpoint(tmp_path, monkeypatch)
    clock, locks, opened = SimpleNamespace(now=0.0), [], []
    def mutation_lock(state_dir, wait_seconds=0):
        lock = authority.MutationLock(state_dir, wait_seconds=wait_seconds)
        locks.append(lock)
        return lock
    monkeypatch.setitem(checkpoint.namespace, 'MutationLock', mutation_lock)
    original_open = Path.open
    def track_acquisition_handle(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        if path == checkpoint.paths.state_dir / 'mutation.lock':
            opened.append(handle)
        return handle
    monkeypatch.setattr(Path, 'open', track_acquisition_handle)
    def retry_sleep(delay):
        assert delay == 0.02 and checkpoint.events == [] and checkpoint.saved == {}
        assert mutation_lock_holder.poll() is None
        clock.now += 15  # Advance the monotonic budget without a real 60s pause.
    monkeypatch.setattr(authority, 'time', SimpleNamespace(monotonic=lambda: clock.now, sleep=retry_sleep))
    calls = []
    for name in ('exclusive_runtime', 'capture', 'restore_runtime'):
        monkeypatch.setitem(checkpoint.namespace, name, lambda *args, name=name, **kwargs: calls.append(name))
    with pytest.raises(authority.MutationLockBusy) as error:
        checkpoint.run()
    assert clock.now == 60 and len(locks) == 1 and locks[0].wait_seconds == 60
    assert calls == [] and checkpoint.events == [] and checkpoint.saved == {}
    assert checkpoint.verified_checkpoint == checkpoint.verified_managed == []
    assert not (checkpoint.paths.da_root / 'backup/checkpoints').exists()
    assert not (checkpoint.paths.state_dir / 'runtime.lock').exists()
    assert not (checkpoint.paths.state_dir / 'traffic.lock').exists()
    assert locks[0].handle is None and len(opened) == 1 and opened[0].closed
    with pytest.raises(RuntimeError, match='exclusive mutation authority'):
        authority.mutation_fd()

    # Execute the existing actual-source busy handler, including holder evidence.
    module = helper()
    monkeypatch.setattr(module.subprocess, 'run', lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, 'bounded diagnostic', ''))
    tree = ast.parse(PROOF.read_text())
    handler, = [node for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler)
                and node.type is not None and ast.unparse(node.type) == 'BlockingIOError']
    caught = ast.Try(body=[ast.Raise(exc=ast.Name(id='error', ctx=ast.Load()))], handlers=[handler], orelse=[], finalbody=[])
    code = compile(ast.fix_missing_locations(ast.Module(body=[caught], type_ignores=[])), str(PROOF), 'exec')
    with pytest.raises(RuntimeError, match=str(mutation_lock_holder.pid) + '/unknown-runtime-holder\\(mutation.lock\\)') as diagnostic_error:
        exec(code, dict(error=error.value, blocked=module.blocked, BlockingIOError=BlockingIOError,
                        ExecutorPaths=SimpleNamespace(from_env=lambda: checkpoint.paths), ROOT=tmp_path, stage='control-checkpoint'))
    assert 'exclusive authority contention' in str(diagnostic_error.value)
    report = json.loads((tmp_path / 'control-checkpoint-lock-holders.json').read_text())
    assert report['holders'] == module.lock_holders(checkpoint.paths.state_dir)
    assert any(row['pid'] == mutation_lock_holder.pid and row['locks'] == ['mutation.lock'] for row in report['holders'])
    assert mutation_lock_holder.poll() is None and calls == []


def test_checkpoint_and_all_runtime_locks_have_explicit_stage_authority_ordering():
    tree = ast.parse(PROOF.read_text())
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'main')
    body = ast.unparse(main)
    assert body.index('stop_durable_programs(') < body.index('session(paths)')
    control = next(node for node in ast.walk(main) if isinstance(node, ast.If) and ast.unparse(node.test) == "stage == 'control'" and 'install_qualified_overlay(' in ast.unparse(node))
    block = ast.unparse(control)
    assert "applied['terminal_outcome'] == 'applied-normal'" in block and 'qualified_checkpoint(' not in block
    successor = next(node for node in ast.walk(main) if isinstance(node, ast.If) and ast.unparse(node.test) == "stage == 'control-checkpoint'")
    block = ast.unparse(successor)
    assert block.index('assert_qualified_overlay_isolated(') < block.index('qualified_checkpoint(') < block.index("'control-result.json'")
    checkpoint = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'qualified_checkpoint')
    block = ast.unparse(checkpoint)
    assert block.index('MutationLock(') < block.index('exclusive_runtime(') < block.index('capture(') < block.index('verify_checkpoint(') < block.index('restore_runtime(') < block.index('health(request)')
    restart = next(node for node in ast.walk(main) if isinstance(node, ast.If) and ast.unparse(node.test) == "stage == 'restart'")
    block = ast.unparse(restart)
    assert 'capture(' not in block and 'DESCRIPTOR' not in block
    assert block.index('exclusive_runtime(') < block.index('restore_runtime(') < block.rindex("method='DELETE'")
    assert not any(isinstance(node, ast.Call) and ast.unparse(node.func) == 'RuntimeLock' for node in ast.walk(tree))


@pytest.mark.parametrize('failure', ['nonzero', 'timeout-bytes', 'timeout-text', 'timeout-empty'])
@pytest.mark.parametrize('diagnostic_failure', ['none', 'diagnostics-timeout', 'copy-timeout'])
def test_failed_stage_preserves_holder_diagnostics_before_container_cleanup(tmp_path, monkeypatch, failure, diagnostic_failure):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment'))
    runner = load('playground_failed_lock_stage', ROOT / 'uv-experiment/run-playground-install-proof.py')
    monkeypatch.setenv('PROOF_EVIDENCE_DIR', str(tmp_path))
    events = []
    monkeypatch.setattr(runner, 'wait_for_boot', lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, 'refuse_existing', lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, 'cleanup', lambda *args, **kwargs: events.append('cleanup'))
    capture_diagnostics = runner.capture_boot_diagnostics
    def diagnostics(*args):
        events.append('diagnostics')
        return capture_diagnostics(*args)
    monkeypatch.setattr(runner, 'capture_boot_diagnostics', diagnostics)
    stdout, stderr = 'partial stage stdout\n', 'restart-quiescence: holders=321/conversion(runtime.lock)'
    partial = (stdout.encode(), stderr.encode()) if failure == 'timeout-bytes' else (stdout, stderr)
    if failure == 'timeout-empty':
        partial = (None, None)
    timeout_error = None
    def run(argv, **kwargs):
        nonlocal timeout_error
        events.append(argv)
        stage_failure = argv[-1] == 'restart' and argv[:2] == ['docker', 'exec']
        if stage_failure:
            assert kwargs['timeout'] == 600
            if failure.startswith('timeout'):
                timeout_error = subprocess.TimeoutExpired(argv, 600, output=partial[0], stderr=partial[1])
                raise timeout_error
            return subprocess.CompletedProcess(argv, 1, stdout, stderr)
        diagnostic = argv[:3] == ['docker', 'logs', '--tail'] or (argv[:2] == ['docker', 'exec'] and argv[3] in ('curl', 'ps', 'sh'))
        copy = argv[:2] == ['docker', 'cp'] and '-failed' in argv[-1]
        if diagnostic or copy:
            assert kwargs['timeout'] == 15
            assert events[-1] != 'cleanup'
            if (diagnostic and diagnostic_failure == 'diagnostics-timeout') or (copy and diagnostic_failure == 'copy-timeout'):
                raise subprocess.TimeoutExpired(argv, 15)
        if 'tar' in argv:
            import io
            import tarfile
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode='w'): pass
            assert '--exclude=terminal-credential.json' in argv
            return subprocess.CompletedProcess(argv, 0, archive.getvalue(), b'')
        return subprocess.CompletedProcess(argv, 0, 'native diagnostic\n' if diagnostic else 'copied evidence\n' if copy else '', '')
    monkeypatch.setattr(runner.subprocess, 'run', run)
    if failure == 'nonzero':
        with pytest.raises(RuntimeError, match='da-26-playground-normal stage=restart: command refused'):
            runner.main()
    else:
        with pytest.raises(subprocess.TimeoutExpired) as error:
            runner.main()
        assert error.value is timeout_error
        assert error.value.stdout == partial[0] and error.value.stderr == partial[1]
        command = next(row for row in json.loads((tmp_path / 'commands.json').read_text()) if row['command'][-1] == 'restart')
        assert command['exit'] is None and command['timeout'] == 600
    copy = next(index for index, event in enumerate(events) if isinstance(event, list) and event[:2] == ['docker', 'cp'] and '-failed' in event[-1])
    assert copy < events.index('diagnostics') < events.index('cleanup')
    assert (tmp_path / 'restart.log').read_text() == ('' if failure == 'timeout-empty' else stdout + stderr)
    for kind in ('container', 'procs', 'wchan'):
        log = (tmp_path / ('restart-failed-' + kind + '.log')).read_text()
        assert ('bounded diagnostic command unavailable or timed out' if diagnostic_failure == 'diagnostics-timeout' else 'native diagnostic') in log
    assert (tmp_path / 'restart-failed-copy.log').read_text() == (
        'bounded evidence copy timed out\n' if diagnostic_failure == 'copy-timeout' else 'copied evidence\n')


@pytest.mark.parametrize('failure', ['none', 'supervisor', 'web-busy', 'roles', 'deadline'])
def test_runtime_restoration_requalifies_roles_before_open_without_starting_durable_pollers(tmp_path, monkeypatch, failure):
    module = helper()
    from docassemble_executor import published
    events = []
    monkeypatch.setenv('DA_ROLE_READY_TIMEOUT', 'original')
    monkeypatch.setattr(module, 'Admission', lambda _: SimpleNamespace(prepare=lambda: events.append('prepare')))
    monkeypatch.setattr(module, 'diagnostics', lambda *args: {'holders': [{'pid': 654, 'role': 'web', 'locks': ['runtime.lock']}]})
    def supervisor(paths, arguments, deadline):
        assert arguments == ['start', *module.RUNTIME_PROGRAMS]
        events.append('start-roles')
        return subprocess.CompletedProcess(arguments, int(failure == 'supervisor'), '', '')
    monkeypatch.setattr(module, 'supervisor', supervisor)
    def start_web(*args):
        events.append('start-web')
        if failure == 'web-busy':
            raise BlockingIOError(11, 'busy')
    monkeypatch.setattr(module, 'start_web', start_web)
    clock = SimpleNamespace(now=0)
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock.now)
    def open_published(_):
        assert 0 < float(module.os.environ['DA_ROLE_READY_TIMEOUT']) <= 120
        events.append('qualify-and-open')
        if failure == 'roles':
            raise published.NormalQualificationError('roles')
        if failure == 'deadline':
            clock.now = 121
    monkeypatch.setattr(published, 'open_published', open_published)
    if failure == 'none':
        module.restore_runtime(SimpleNamespace(state_dir=tmp_path), tmp_path, 'restore')
        assert events == ['prepare', 'start-roles', 'start-web', 'qualify-and-open']
    else:
        with pytest.raises(RuntimeError, match='restore:.*654/web'):
            module.restore_runtime(SimpleNamespace(state_dir=tmp_path), tmp_path, 'restore')
    assert module.os.environ['DA_ROLE_READY_TIMEOUT'] == 'original'


@pytest.mark.parametrize('unavailable', ['ps', 'ss'])
def test_holder_evidence_survives_bounded_process_or_socket_diagnostic_timeout(tmp_path, monkeypatch, unavailable):
    module = helper()
    monkeypatch.setattr(module, 'lock_holders', lambda _: [{'pid': 987, 'role': 'celerysingle', 'locks': ['runtime.lock'], 'wchan': 'do_wait'}])
    def run(argv, **kwargs):
        assert kwargs['timeout'] == 15
        if argv[0] == unavailable:
            raise subprocess.TimeoutExpired(argv, 15)
        return subprocess.CompletedProcess(argv, 0, 'diagnostic', '')
    monkeypatch.setattr(module.subprocess, 'run', run)
    with pytest.raises(RuntimeError, match='987/celerysingle'):
        module.blocked(SimpleNamespace(state_dir=tmp_path), tmp_path, 'restart', 'exclusive runtime lock did not quiesce')
    assert json.loads((tmp_path / 'restart-lock-holders.json').read_text())['holders'][0]['wchan'] == 'do_wait'
    assert {'restart-procs.log', 'restart-sockets.log'} <= {path.name for path in tmp_path.iterdir()}
