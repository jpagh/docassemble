"""Slice2 real controller/reconcile/resume orchestration and private producer cuts.

No image/PID1 claim: only external services/kernel observations are doubled.
The collector itself and private authorization/atomic publication are real code.
"""
# ruff: noqa: F811 - imported pytest fixtures are also fixture argument names
from dataclasses import replace
import builtins
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from docassemble_executor import boot_observation, controller, installation, resumption_capture as producer, fixture_boot

INVALIDATE_NORMAL = installation.Installation.invalidate_normal
REAL_COLLECT_CHILD = producer.collect_child
from docassemble_executor.admission import Admission
from playground_overlay_fixture import ROOT, load
from test_playground_control_resumption import helper, checkpoint, armed, boot, PREPARATION  # noqa: F401, F811 - pytest fixture exports
from test_playground_control_readback import resumed_control  # noqa: F401 - pytest fixture export
from test_playground_control_authority import authority  # noqa: F401 - pytest fixture export
from resumption_terminal_api_fixture import API_KEY, terminal_api_factory


def write_credential(worker, **changes):
    now = time.monotonic_ns()
    value = {'format': 1, 'binding': worker.binding, 'authorization_sha256': producer.sha(producer.canonical(worker.authorization)),
             'actor_id': '1', 'api_key': API_KEY, 'issued_ns': now, 'expires_ns': now + 600_000_000_000}
    value.update(changes)
    path = worker.directory / 'terminal-credential.json'
    path.write_bytes(producer.canonical(value))
    path.chmod(0o600)
    return value


@pytest.fixture
def fixed_code(armed, monkeypatch, tmp_path):
    worker = armed
    code, executor, shared = tmp_path / 'fixed-code', tmp_path / 'fixed-executor', tmp_path / 'fixed-shared'
    code.mkdir()
    executor.mkdir()
    shared.mkdir()
    for name in worker.helper.SOURCE_PATHS:
        target = producer.fixed_path(name, executor, shared, code)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    # Synthetic source layout is not an actual image import-origin assertion.
    monkeypatch.setattr(producer, 'verify_loaded_sources', lambda *_: None)
    monkeypatch.setattr(producer, 'BASE', worker.base)
    monkeypatch.setattr(producer, 'CODE', code)
    monkeypatch.setattr(producer, 'EXECUTOR_CODE', executor)
    monkeypatch.setattr(producer, 'SHARED_CODE', shared)
    monkeypatch.setattr(producer, 'REPOSITORY', ROOT)
    monkeypatch.setattr(producer, 'observe_boot', lambda: boot('200'))
    manifest = code / 'build-sources.json'
    manifest.write_bytes(producer.canonical({'format': 1, 'producer_sources': worker.authorization['producer_sources'],
                                            'python': producer.PYTHON}))
    manifest.chmod(0o600)
    collector = load('native_fixed_collector', code / 'playground_control_collector.py')
    monkeypatch.setattr(collector, 'observe_parent_boot', lambda expected: boot('200'))
    worker.code, worker.executor, worker.shared, worker.collector = code, executor, shared, collector
    worker.terminal_api = terminal_api_factory(worker.control.authority.engine, worker.control.authority.tables, monkeypatch)
    worker.terminal_app = worker.terminal_api.app_for(worker.control.authority.engine)
    write_credential(worker)
    try:
        yield worker
    finally:
        worker.terminal_api.mappings.dispose()


def admitted(control):
    status = controller.status(control.paths)
    assert status['mode'] == 'normal' and status['normal_ready'] is True
    assert Admission(control.paths.state_dir).state() == {'mode': 'open', 'detail': 'verified service', 'consumers': True}
    assert (control.paths.run_dir / 'ready').exists()
    assert control.generations() == [2]
    assert control.calls == [[control.paths.uv_binary, '--version']]


def real_collector(worker, monkeypatch):
    """Only PostgreSQL connection/schema construction, HTTP and process boundaries."""
    from docassemble.base.managed_preparation import Preparation
    from docassemble_executor import roles
    import urllib.request
    control = worker.control
    monkeypatch.setattr('sqlalchemy.create_engine', lambda *args, **kwargs: control.authority.engine)
    monkeypatch.setattr(control.authority.engine, 'dispose', lambda: None)
    def construct(service, engine, authorize, prefix):
        service.engine, service.tables, service.prefix, service.authorize = engine, control.authority.tables, prefix, authorize
    monkeypatch.setattr(Preparation, '__init__', construct)
    monkeypatch.setattr(roles, 'process_identities', lambda paths: {check.name: check.processes for check in control.checks})
    class Response:
        def __init__(self, code, body): self.code, self.body = code, body.encode()
        def read(self, limit): return self.body[:limit]
        def __enter__(self): return self
        def __exit__(self, *args): pass
    original_opener = urllib.request.build_opener
    def build(*handlers):
        real = original_opener(*handlers)
        def response(request, data=None, timeout=5):
            assert 0 < timeout <= 5
            if isinstance(request, str):
                return real.open(request, data=data, timeout=timeout)
            from urllib.parse import urlsplit
            parts = urlsplit(request.full_url)
            if parts.port != control.paths.web_port:
                return real.open(request, timeout=timeout)
            path = parts.path + ('?' + parts.query if parts.query else '')
            if parts.path == '/api/package_update_status':
                reply = worker.terminal_app.test_client().get(path, headers=dict(request.header_items()))
                code, body = reply.status_code, reply.get_data(as_text=True)
            else:
                assert not request.has_header('X-api-key')
                code, body = control.http(path)
            return Response(code, body)
        return SimpleNamespace(open=response)
    monkeypatch.setattr(urllib.request, 'build_opener', build)
    return lambda payload, deadline: worker.collector.collect_event(payload, control.authority.helper, worker.helper)


def orchestrate(worker, monkeypatch, *, capture=True, failure=None):
    """Execute controller.boot itself; external startup/service boundaries only."""
    control = worker.control
    monkeypatch.setenv('DA_UV_MANAGED', 'true')
    monkeypatch.setenv('DA_PREPARATION_DATABASE_URL', 'sqlite://')
    monkeypatch.setenv(producer.ACTIVATION, 'true' if capture else 'false')
    real_ingress = controller.start_ingress
    monkeypatch.setattr(controller, 'start_ingress', lambda port, backend, admission, status: real_ingress(0, backend, admission, status))
    monkeypatch.setattr(controller, 'load_context', lambda paths: control.context)
    monkeypatch.setattr(controller, 'start_supervisor', lambda paths: controller.Check('supervisor', True))
    monkeypatch.setattr('docassemble_executor.legacy_adoption.observe_adoption', lambda *args: None)
    monkeypatch.setattr('docassemble_executor.image_migration.observe_migration', lambda *args, **kwargs: None)
    monkeypatch.setattr('docassemble_executor.installation.InstallationPoller.reconcile_interrupted', lambda *args: None)
    monkeypatch.setattr('docassemble_executor.installation.InstallationPoller.report_stopped_boot', lambda *args: None)
    monkeypatch.setattr(boot_observation, 'create_engine', lambda *args, **kwargs: control.authority.engine)
    monkeypatch.setattr(control.authority.engine, 'dispose', lambda: None)
    def construct(observer, engine, authorize, prefix):
        observer.engine, observer.tables, observer.prefix = engine, control.authority.tables, prefix
        observer._now = control.observer._now
    monkeypatch.setattr(boot_observation.BootObservation, '__init__', construct)
    collector = real_collector(worker, monkeypatch)
    monkeypatch.setattr(producer, 'collect_child', collector)
    if failure in ('timeout', 'late', 'oversize', 'nonzero', 'partial'):
        # Restore the real parent deadline manager; double process startup only.
        real_collect = REAL_COLLECT_CHILD
        real_popen = subprocess.Popen
        bodies = {'timeout': 'import time;time.sleep(30)',
                  'late': 'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(.5);print("{}",end="")',
                  'oversize': 'import sys;sys.stdout.write("x"*3000000)',
                  'nonzero': 'raise SystemExit(1)', 'partial': 'print("{",end="")'}
        def process(argv, **kwargs):
            assert argv == [producer.PYTHON, '-I', '-B', str(worker.code / 'playground_control_collector.py')]
            return real_popen([sys.executable, '-I', '-B', '-c', bodies[failure]], **kwargs)
        monkeypatch.setattr(producer.subprocess, 'Popen', process)
        monkeypatch.setattr(producer, 'collect_child', lambda payload, deadline: real_collect(payload, time.monotonic_ns() + 150_000_000))
    elif failure == 'collector':
        monkeypatch.setattr(producer, 'collect_child', lambda *args: (_ for _ in ()).throw(ValueError('private diagnostic')))
    elif failure == 'escaping-hook':
        monkeypatch.setattr(producer.BootCaptureSession, 'capture', lambda *args: (_ for _ in ()).throw(RuntimeError('private diagnostic')))
    elif failure == 'setup':
        monkeypatch.setattr(producer, 'begin_boot_capture', lambda *args: (_ for _ in ()).throw(RuntimeError('private diagnostic')))
    elif failure == 'admission':
        real_open = Admission.open
        monkeypatch.setattr(Admission, 'open', lambda self, **kwargs: False if kwargs.get('expected_mode') == 'preparing' else real_open(self, **kwargs))
        monkeypatch.setattr('docassemble_executor.installation.Installation.invalidate_normal', lambda *args: None)
    starts = []
    def supervisor(paths, arguments):
        assert producer.ACTIVATION not in os.environ
        assert arguments[0] == 'start'
        starts.append(arguments[1])
        if failure != 'admission': admitted(control)
        # MutationLock was actually released before durable workers start.
        from docassemble_executor.authority import MutationLock
        with MutationLock(paths.state_dir): pass
        return subprocess.CompletedProcess(arguments, 0, '', '')
    monkeypatch.setattr('docassemble_executor.supervision.supervisor_command', supervisor)
    sessions = []
    original_begin = producer.begin_boot_capture
    def begin(value):
        result = original_begin(value)
        if result is not None: sessions.append(result)
        return result
    monkeypatch.setattr(producer, 'begin_boot_capture', begin)
    def run(executor):
        assert producer.ACTIVATION not in os.environ
        assert starts == ['durable-preparation', 'durable-installation']
        if failure != 'admission': admitted(control)
        if sessions:
            session = sessions[0]
            assert session.chain is None
            if session.sealed:
                assert session.admission_fd is not None and not os.get_inheritable(session.admission_fd)
                identity = os.fstat(session.admission_fd)
                assert identity.st_ino == (control.paths.state_dir / 'admission.json').stat().st_ino
        return 0
    monkeypatch.setattr(controller.Executor, 'run', run)
    assert fixture_boot.boot(control.paths) == 0
    assert all(session.admission_fd is None and session.chain is None for session in sessions)
    return sessions


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('resumed_control', ['process-boundary', 'root-wrapper'], indirect=True)
def test_resumption_capture_real_controller_boot_exact_event_and_pid_lifetime_fd(fixed_code, monkeypatch):
    worker = fixed_code
    sessions = orchestrate(worker, monkeypatch)
    assert len(sessions) == 1 and sessions[0].sealed
    with worker.helper.ControlResumptionChain(worker.binding, worker.base) as chain:
        authorization, event = worker.helper.read_authorized_event(chain, PREPARATION)
        assert event['reconciliation']['host_generation'] == 1
        assert event['resumption']['host_generation'] == 2
        assert event['role_checks'] == [check.to_dict() for check in worker.control.checks]
        assert event['boot'] == boot('200') and authorization == worker.authorization
    assert not list(worker.directory.glob('.capture-*'))
    original_record = (worker.directory / 'resumption-event.json').read_bytes()
    assert producer.begin_boot_capture('true') is None  # Same-container replay.
    monkeypatch.setattr(producer, 'observe_boot', lambda: boot('300'))
    assert producer.begin_boot_capture('true') is None  # Crash/new-boot replay.
    assert (worker.directory / 'resumption-event.json').read_bytes() == original_record


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('mutation', ['owner', 'mode', 'hardlink', 'closing-append', 'closing-inplace', 'closing-replace'])
def test_fixed_collector_refuses_worker_audit_metadata_and_closing_cut_mutation(fixed_code, monkeypatch, mutation):
    w = fixed_code
    path = w.control.authority.helper.AUDIT
    if mutation == 'owner':
        os.chown(path, 0, 0)
    elif mutation == 'mode':
        path.chmod(0o664)
    elif mutation == 'hardlink':
        os.link(path, path.parent / 'alias')
    else:
        capture = w.control.authority.helper.read_control_capture
        cuts = []
        def closing_capture(*args, **kwargs):
            result = capture(*args, **kwargs)
            cuts.append(result[0])
            if len(cuts) == 2:
                if mutation == 'closing-append':
                    with path.open('ab') as output:
                        output.write(b'new')
                elif mutation == 'closing-inplace':
                    with path.open('r+b') as output:
                        output.write(b'changed')
                else:
                    replacement = path.parent / 'replacement'
                    replacement.write_bytes(path.read_bytes())
                    os.chown(replacement, path.stat().st_uid, path.stat().st_gid)
                    replacement.chmod(0o644)
                    replacement.replace(path)
            return result
        monkeypatch.setattr(w.control.authority.helper, 'read_control_capture', closing_capture)
    sessions = orchestrate(w, monkeypatch)
    assert len(sessions) == 1 and not sessions[0].sealed
    assert not (w.directory / 'resumption-event.json').exists()
    assert not (w.directory / 'resumption-audit.bin').exists()
    admitted(w.control)  # Supplemental refusal never changes product admission.
    if mutation.startswith('closing'):
        assert len(cuts) == 2 and cuts[0] == cuts[1]


@pytest.mark.parametrize('configured', [None, 'da-environment', 'nobody'])
def test_fixed_collector_transports_only_validated_configured_worker_identity(monkeypatch, configured):
    import pwd
    if configured is None:
        monkeypatch.delenv('DA_ENVIRONMENT_USER', raising=False)
    else:
        monkeypatch.setenv('DA_ENVIRONMENT_USER', configured)
    assert pwd.getpwnam(configured or 'da-environment').pw_uid != 0
    for key in ('DA_CAPTURE_CONTROL_RESUMPTION', 'DA_PREPARATION_DATABASE_URL', 'DA_SECRET', 'UV_BINARY', 'PYTHONPATH'):
        monkeypatch.setenv(key, 'excluded-synthetic-value')
    seen = []
    def popen(argv, **kwargs):
        seen.append(kwargs['env'])
        assert argv == [producer.PYTHON, '-I', '-B', str(producer.CODE / 'playground_control_collector.py')]
        assert {k: v for k, v in kwargs['env'].items() if k.startswith('DA_')} == (
            {} if configured is None else {'DA_ENVIRONMENT_USER': configured})
        assert not any(k.startswith(('UV_', 'PYTHONPATH')) for k in kwargs['env'])
        assert kwargs['env']['PYTHONDONTWRITEBYTECODE'] == '1'
        raise RuntimeError('validated environment startup seam')
    monkeypatch.setattr(producer.subprocess, 'Popen', popen)
    with pytest.raises(RuntimeError, match='startup seam'):
        producer.collect_child({}, time.monotonic_ns() + 1_000_000_000)
    assert len(seen) == 1


@pytest.mark.parametrize('configured', ['root', '', 'missing-playground-audit-worker'])
def test_fixed_collector_refuses_invalid_configured_worker_before_launch(monkeypatch, configured):
    monkeypatch.setenv('DA_ENVIRONMENT_USER', configured)
    def forbidden(*args, **kwargs):
        pytest.fail('invalid configured worker reached subprocess launch')
    monkeypatch.setattr(producer.subprocess, 'Popen', forbidden)
    with pytest.raises((AssertionError, KeyError)):
        producer.collect_child({}, time.monotonic_ns() + 1_000_000_000)


@pytest.mark.parametrize('failure', ['collector', 'escaping-hook', 'setup', 'admission', 'timeout', 'late', 'oversize', 'nonzero', 'partial'])
@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_real_controller_failure_preserves_durable_startup(fixed_code, monkeypatch, failure):
    worker = fixed_code
    orchestrate(worker, monkeypatch, failure=failure)
    assert not (worker.directory / 'resumption-event.json').exists()
    assert not list(worker.directory.glob('.capture-*'))
    with worker.helper.ControlResumptionChain(worker.binding, worker.base): pass
    if failure != 'admission': admitted(worker.control)
    else:
        assert Admission(worker.control.paths.state_dir).state()['mode'] == 'closed'
        assert not (worker.control.paths.run_dir / 'ready').exists()


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_optout_is_inert_in_real_controller(fixed_code, monkeypatch):
    def forbidden(*args): pytest.fail('optout performed evidence IO')
    monkeypatch.setattr(producer, 'begin_boot_capture', forbidden)
    orchestrate(fixed_code, monkeypatch, capture=False)
    assert not (fixed_code.base / 'producer.started').exists()
    assert not (fixed_code.directory / 'resumption-event.json').exists()


def test_resumption_capture_no_locator_initial_boot_creates_nothing(tmp_path, monkeypatch):
    base = tmp_path / 'absent'
    monkeypatch.setattr(producer, 'BASE', base)
    assert producer.begin_boot_capture('true') is None and not base.exists()
    base.mkdir(mode=0o700)
    assert producer.begin_boot_capture('true') is None and list(base.iterdir()) == []
    if os.geteuid() != 0:
        return  # Nonroot absent-locator no-op only, not root consumption evidence.
    # Existing malformed locator consumes the fixed slot before decode/code load.
    (base / 'armed.json').write_bytes(b'bad')
    assert producer.begin_boot_capture('true') is None
    assert (base / 'producer.started').exists()
    (base / 'armed.json').write_bytes(b'{}')
    assert producer.begin_boot_capture('true') is None


@pytest.mark.parametrize('failure', ['authorization', 'locator', 'checkpoint', 'manifest', 'source', 'source-link', 'preboot', 'missing-code'])
@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_invalid_arm_never_accepts_session(fixed_code, monkeypatch, failure):
    w = fixed_code
    if failure == 'authorization': (w.directory / 'authorization.json').write_bytes(b'{"format":true}')
    elif failure == 'locator': (w.base / 'armed.json').write_bytes(b'{}')
    elif failure == 'checkpoint': (w.directory / 'checkpoint-complete.json').write_bytes(b'{}')
    elif failure == 'manifest': (w.code / 'build-sources.json').write_bytes(b'{}')
    elif failure == 'source': (w.code / 'playground_control_authority.py').write_bytes(b'raise RuntimeError()')
    elif failure == 'source-link':
        p = w.code / 'playground_control_authority.py';p.unlink();p.symlink_to(PREPARATION / p.name)
    elif failure == 'preboot': monkeypatch.setattr(producer, 'observe_boot', lambda: boot())
    elif failure == 'missing-code': (w.code / 'playground_control_handoff.py').unlink()
    assert producer.begin_boot_capture('true') is None
    assert (w.base / 'producer.started').exists()
    if failure == 'checkpoint':
        with pytest.raises((AssertionError, KeyError)), w.helper.ControlResumptionChain(w.binding, w.base): pass
    else:
        with w.helper.ControlResumptionChain(w.binding, w.base): pass


@pytest.mark.parametrize('cut', ['collect', 'envelope', 'session', 'projection', 'audit-write', 'audit-fsync',
                                 'audit-rename', 'directory-fsync', 'event-write', 'event-check', 'event-rename', 'deadline',
                                 'audit-deadline', 'event-deadline', 'slow-event-fsync'])
@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_every_precommit_failure_no_seal_and_same_admission(fixed_code, monkeypatch, cut):
    w, control = fixed_code, fixed_code.control
    session = producer.begin_boot_capture('true')
    assert session is not None
    collector = real_collector(w, monkeypatch)
    def child(payload, deadline):
        result = collector(payload, deadline)
        if cut == 'collect': raise ValueError('collector validation failed')
        if cut == 'envelope': result['format'] = True
        if cut == 'session': result['session_id'] = 'f' * 32
        if cut == 'projection': result['event']['resumption'] = {}
        if cut == 'deadline':
            monkeypatch.setattr(producer.time, 'monotonic_ns', lambda: deadline + 1)
        return result
    monkeypatch.setattr(producer, 'collect_child', child)
    monkeypatch.setenv('DA_PREPARATION_DATABASE_URL', 'sqlite://')
    real_prepare = producer.BootCaptureSession._prepare
    def prepare(self, kind, raw, pending, deadline):
        if (kind == 'audit' and cut == 'audit-write') or (kind == 'event' and cut == 'event-write'): raise OSError('write failed')
        name = real_prepare(self, kind, raw, pending, deadline)
        if kind == 'event' and cut == 'event-check': raise OSError('validation failed')
        if cut == kind + '-deadline': monkeypatch.setattr(producer.time, 'monotonic_ns', lambda: deadline + 1)
        return name
    monkeypatch.setattr(producer.BootCaptureSession, '_prepare', prepare)
    real_rename = producer.rename_no_replace
    def rename(directory, temporary, final):
        if cut == ('audit-rename' if final.endswith('.bin') else 'event-rename'): raise OSError('rename failed')
        return real_rename(directory, temporary, final)
    monkeypatch.setattr(producer, 'rename_no_replace', rename)
    real_fsync = os.fsync
    slow_reached = []
    if cut == 'slow-event-fsync': monkeypatch.setattr(producer, 'BUDGET_NS', 500_000_000)
    def fsync(fd):
        if cut == 'directory-fsync' and os.path.isdir('/proc/self/fd/' + str(fd)): raise OSError('fsync failed')
        if cut == 'audit-fsync' and '.capture-audit-' in os.readlink('/proc/self/fd/' + str(fd)): raise OSError('fsync failed')
        if cut == 'slow-event-fsync' and '.capture-event-' in os.readlink('/proc/self/fd/' + str(fd)):
            slow_reached.append(True)
            time.sleep(.55)
        return real_fsync(fd)
    # Install these failure cuts only after normal SQL/local/status writes succeed.
    real_capture = producer.BootCaptureSession.capture
    def capture(*args):
        monkeypatch.setattr(os, 'fsync', fsync)
        real_capture(*args)
        monkeypatch.setattr(os, 'fsync', real_fsync)
    monkeypatch.setattr(producer.BootCaptureSession, 'capture', capture)
    observation = control.reconcile()
    status = fixture_boot.resume_published_boot(control.context, control.observer, observation,
                dict(observation, mode='maintenance'), capture_session=session)
    assert status['normal_ready'] is True
    admitted(control)
    if cut == 'slow-event-fsync': assert slow_reached == [True]
    assert not session.sealed and session.admission_fd is None and session.chain is None
    assert not (w.directory / 'resumption-event.json').exists() and not list(w.directory.glob('.capture-*'))
    with w.helper.ControlResumptionChain(w.binding, w.base): pass
    session.capture(control.context, observation, status['publication'], control.checks, None)
    assert not (w.directory / 'resumption-event.json').exists()  # No second/late attempt.


def test_resumption_capture_atomic_commit_never_overwrites_and_no_postcommit_fsync(tmp_path):
    directory = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        (tmp_path / 'pending').write_bytes(b'complete')
        producer.rename_no_replace(directory, 'pending', 'final')
        assert (tmp_path / 'final').read_bytes() == b'complete' and not (tmp_path / 'pending').exists()
        (tmp_path / 'pending').write_bytes(b'other')
        with pytest.raises(FileExistsError): producer.rename_no_replace(directory, 'pending', 'final')
        assert (tmp_path / 'final').read_bytes() == b'complete'
    finally: os.close(directory)


@pytest.mark.parametrize('kind', ['hang', 'trickle', 'oversize', 'partial', 'nonzero', 'late', 'descendant'])
def test_resumption_capture_parent_deadline_real_process_no_late_output(tmp_path, monkeypatch, kind):
    code = tmp_path / 'code';code.mkdir()
    script = code / 'playground_control_collector.py'
    sources = {
        'hang': 'import time; time.sleep(30)',
        'trickle': 'import sys,time\nwhile True: sys.stdout.write(" ");sys.stdout.flush();time.sleep(.02)',
        'oversize': 'import sys;sys.stdout.write("x"*3000000);sys.stdout.flush()',
        'partial': 'print("{",end="")',
        'nonzero': 'raise SystemExit(1)',
        'late': 'import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(.5);print("{}",end="")',
        'descendant': 'import os,time\nif os.fork()==0: time.sleep(30)\nelse: os._exit(0)',
    }
    script.write_text(sources[kind])
    monkeypatch.setattr(producer, 'CODE', code)
    monkeypatch.setattr(producer, 'PYTHON', sys.executable)
    started = time.monotonic()
    with pytest.raises((AssertionError, ValueError, TimeoutError, subprocess.TimeoutExpired, BrokenPipeError)):
        producer.collect_child({'format': 1}, time.monotonic_ns() + 150_000_000)
    assert time.monotonic() - started < 1.5
    assert not (code / 'resumption-event.json').exists()


@pytest.mark.parametrize('activation', [None, 'false', 'TRUE', '1', '', 'garbage'])
def test_resumption_capture_disabled_boot_does_not_import_evidence(monkeypatch, tmp_path, activation):
    # Boot-entry activation removal runs before the first existing child seam.
    paths = replace(controller.ExecutorPaths.from_env(), state_dir=tmp_path)
    imports = builtins.__import__
    def guarded(name, *args, **kwargs):
        assert 'resumption_capture' not in name and 'playground_control' not in name
        return imports(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', guarded)
    if activation is None: monkeypatch.delenv(producer.ACTIVATION, raising=False)
    else: monkeypatch.setenv(producer.ACTIVATION, activation)
    def ingress(*args):
        assert producer.ACTIVATION not in os.environ
        raise RuntimeError('stop at first external seam')
    monkeypatch.setattr(controller, 'start_ingress', ingress)
    with pytest.raises(RuntimeError, match='first external seam'): fixture_boot.boot(paths)


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_real_event_fixed_collector_native_process(fixed_code, monkeypatch, tmp_path):
    """Real pipe/deadline/main/SQL/local/HTTP/seal; test-only external-service driver.

    Not baked PID1 evidence: fixed paths and kernel/process/SQLite construction
    alone are redirected by the isolated driver; collector source is unchanged.
    """
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    w, control = fixed_code, fixed_code.control
    database = tmp_path / 'fresh-collector.sqlite'
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    api_engine = create_engine('sqlite:///' + str(database), poolclass=NullPool)
    terminal_app = w.terminal_api.app_for(api_engine)
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith('/api/package_update_status'):
                reply = terminal_app.test_client().get(self.path, headers=dict(self.headers))
                code, body = reply.status_code, reply.get_data(as_text=True)
            else:
                assert 'X-API-Key' not in self.headers
                code, body = control.http(self.path)
            self.send_response(code)
            self.end_headers()
            self.wfile.write(body.encode())
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    control.context.paths = replace(control.paths, web_port=server.server_port)
    driver = tmp_path / 'native-external-services.py'
    processes = {check.name: check.processes for check in control.checks}
    # No callbacks/paths from authorization: this is only an external native test
    # driver. The actual collector main/dependency loader and all SQL reads run.
    driver.write_text("""import importlib.machinery,sys,types
from pathlib import Path
def source_code(self, fullname):
    filename = self.get_filename(fullname)
    return compile(Path(filename).read_bytes(), filename, 'exec', dont_inherit=True)
importlib.machinery.SourceFileLoader.get_code = source_code
import docassemble_executor
docassemble_executor.__path__.append(%r)
from docassemble_executor import resumption_capture as producer, roles
producer.CODE = Path(%r)
producer.EXECUTOR_CODE = Path(%r)
producer.SHARED_CODE = Path(%r)
# External native layout intentionally does not claim baked import origins.
producer.verify_loaded_sources = lambda *_: None
roles.process_identities = lambda paths: %r
from sqlalchemy import create_engine as real_engine
import sqlalchemy
sqlalchemy.create_engine = lambda *args, **kwargs: real_engine('sqlite:///' + %r, poolclass=kwargs['poolclass'])
from docassemble.base.managed_preparation import Preparation
from docassemble.base.managed_records import preparation_tables
def construct(service, engine, authorize, prefix):
    service.engine,service.prefix,service.tables = engine,prefix,preparation_tables(prefix)
Preparation.__init__ = construct
module = types.ModuleType('native_collector')
module.__file__ = str(producer.CODE / 'playground_control_collector.py')
exec(compile(Path(module.__file__).read_bytes(), module.__file__, 'exec'), module.__dict__)
module.observe_parent_boot = lambda expected: expected
original_load = module.load_dependencies
def dependencies(raw):
    authority,resumption = original_load(raw)
    authority.AUDIT = Path(%r)
    return authority,resumption
module.load_dependencies = dependencies
module.main()
""" % (str(ROOT / "uv-experiment/fixture/executor/docassemble_executor"), str(w.code), str(w.executor), str(w.shared), processes, str(database), str(control.authority.helper.AUDIT)))
    real_popen = subprocess.Popen
    launches = []
    def popen(argv, **kwargs):
        assert argv == [producer.PYTHON, '-I', '-B', str(w.code / 'playground_control_collector.py')]
        assert kwargs['close_fds'] is True and kwargs['start_new_session'] is True
        assert {key: value for key, value in kwargs['env'].items() if key.startswith('DA_')} == {
            'DA_ENVIRONMENT_USER': os.environ['DA_ENVIRONMENT_USER']}
        assert not any(key.startswith(('UV_', 'PYTHONPATH')) for key in kwargs['env'])
        assert API_KEY not in producer.canonical(kwargs['env']).decode() and API_KEY not in ' '.join(argv)
        import sqlite3
        destination = sqlite3.connect(database)
        with control.authority.engine.connect() as connection:
            connection.connection.driver_connection.backup(destination)
        destination.close()
        child = real_popen([sys.executable, '-I', '-B', str(driver)], **kwargs)
        launches.append(child)
        return child
    monkeypatch.setattr(producer.subprocess, 'Popen', popen)
    monkeypatch.setenv('DA_PREPARATION_DATABASE_URL', 'sqlite://')
    session = producer.begin_boot_capture('true')
    assert session is not None
    try:
        observation = control.reconcile()
        fixture_boot.resume_published_boot(control.context, control.observer, observation,
            dict(observation, mode='maintenance'), capture_session=session)
        admitted(control)
        assert len(launches) == 1 and launches[0].returncode == 0 and session.sealed
        with w.helper.ControlResumptionChain(w.binding, w.base) as chain:
            _, event = w.helper.read_authorized_event(chain, PREPARATION)
            assert event['resumption']['host_generation'] == 2
            assert event['collection']['finished_ns'] - event['collection']['started_ns'] <= 5_000_000_000
        assert session.admission_fd is not None and not os.get_inheritable(session.admission_fd)
        assert API_KEY.encode() not in (w.directory / 'resumption-event.json').read_bytes()
        assert API_KEY.encode() not in (w.directory / 'resumption-audit.bin').read_bytes()
        assert not hasattr(session, 'terminal_credential') and not hasattr(session, 'api_key')
    finally:
        session.close()
        server.shutdown()
        server.server_close()
        api_engine.dispose()


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_initial_boot_entry_before_arm_does_not_consume_restart(checkpoint, monkeypatch, tmp_path):
    w = checkpoint
    monkeypatch.setattr(producer, 'BASE', w.base)
    # Execute the real opt-in initial controller entry to its first external child
    # launch. This cut precedes install/checkpoint/arm authority and creates no slot.
    monkeypatch.setenv(producer.ACTIVATION, 'true')
    def external_start(*args):
        assert producer.ACTIVATION not in os.environ
        assert not (w.base / 'producer.started').exists()
        raise RuntimeError('initial external service boundary')
    monkeypatch.setattr(controller, 'start_ingress', external_start)
    with pytest.raises(RuntimeError, match='initial external service boundary'):
        fixture_boot.boot(w.control.paths)
    assert not (w.base / 'producer.started').exists()
    with w.helper.ControlResumptionArm(w.binding, w.base) as chain:
        value = chain.arm(w.control.authority.engine, 'proof_', w.control.paths, w.control.authority.service,
            preparation=PREPARATION, preboot=boot(), image_id='d' * 64,
            producer_sources=w.helper.producer_source_manifest(PREPARATION))
    assert value['preboot'] == boot() and (w.base / 'armed.json').exists()
    assert not (w.base / 'producer.started').exists()


@pytest.mark.parametrize('step', ['sql', 'reported', 'local-status', 'final-status', 'ready', 'admission'])
@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_no_hook_before_every_normal_success_boundary(fixed_code, monkeypatch, step):
    w, control = fixed_code, fixed_code.control
    session = producer.begin_boot_capture('true')
    assert session is not None
    monkeypatch.setattr(installation.Installation, 'invalidate_normal', INVALIDATE_NORMAL)
    monkeypatch.setattr(installation.Installation, '_now', control.observer._now)
    calls = []
    monkeypatch.setattr(session, 'capture', lambda *args: calls.append(args))
    def fail_once(function):
        failed = False
        def call(*args, **kwargs):
            nonlocal failed
            if not failed:
                failed = True
                raise OSError('external success boundary failed')
            return function(*args, **kwargs)
        return call
    if step == 'sql': monkeypatch.setattr(control.observer, 'record_resumed', fail_once(control.observer.record_resumed))
    elif step == 'reported': monkeypatch.setattr(boot_observation, '_atomic_write_json', fail_once(boot_observation._atomic_write_json))
    elif step == 'local-status': monkeypatch.setattr(controller, '_write_status', fail_once(controller._write_status))
    elif step == 'final-status': monkeypatch.setattr(boot_observation, 'write_status', fail_once(boot_observation.write_status))
    elif step == 'ready': monkeypatch.setattr(controller, '_mark_ready', fail_once(controller._mark_ready))
    else: monkeypatch.setattr(Admission, 'open', lambda *args, **kwargs: False)
    try:
        observation = control.reconcile()
        result = fixture_boot.resume_published_boot(control.context, control.observer, observation,
            dict(observation, mode='maintenance'), capture_session=session)
        assert result['normal_ready'] is False and calls == []
        assert Admission(control.paths.state_dir).state()['mode'] == 'closed'
        assert not (control.paths.run_dir / 'ready').exists()
        assert not (w.directory / 'resumption-event.json').exists()
    finally: session.close()
    with w.helper.ControlResumptionChain(w.binding, w.base): pass


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_final_commit_has_no_late_fallible_publication_work(fixed_code, monkeypatch):
    w = fixed_code
    original_rename, original_fsync = producer.rename_no_replace, os.fsync
    committed, calls = False, []
    def fsync(fd):
        assert not committed, 'fsync after visible seal'
        calls.append('fsync')
        return original_fsync(fd)
    def rename(directory, temporary, final):
        nonlocal committed
        original_rename(directory, temporary, final)
        if final == 'resumption-event.json':
            committed = True
            assert (w.directory / final).exists()
    monkeypatch.setattr(os, 'fsync', fsync)
    monkeypatch.setattr(producer, 'rename_no_replace', rename)
    sessions = orchestrate(w, monkeypatch)
    assert committed and sessions[0].sealed and calls


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_source_mismatch_refused_before_dependency_execution(fixed_code, monkeypatch):
    w = fixed_code
    (w.code / 'playground_control_handoff.py').write_bytes(b'raise RuntimeError("must not execute")')
    monkeypatch.setattr(producer, 'load_handoff', lambda *args: pytest.fail('unbound dependency executed'))
    assert producer.begin_boot_capture('true') is None
    assert (w.base / 'producer.started').exists()


@pytest.mark.parametrize('case', ['valid', 'absent', 'rejected', 'scope', 'ip'])
@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_real_terminal_api_authentication_contract(fixed_code, case):
    w = fixed_code
    headers = {} if case == 'absent' else {'X-API-Key': 'x' * 32 if case == 'rejected' else API_KEY}
    if case in ('scope', 'ip'):
        info = dict(w.terminal_api.info)
        info['permissions' if case == 'scope' else 'constraints'] = ['unrelated' if case == 'scope' else '192.0.2.1']
        key = next(iter(w.terminal_api.records))
        w.terminal_api.records[key] = json.dumps(info).encode()
    reply = w.terminal_app.test_client().get('/api/package_update_status?request_id=' +
        w.control.proof['authority']['applied']['request_id'], headers=headers)
    assert reply.status_code == (200 if case == 'valid' else 403)
    if case == 'valid':
        assert reply.json['request_id'] == w.control.proof['authority']['applied']['request_id']
        assert reply.json['terminal_outcome'] == 'applied-normal' and reply.json['terminal'] is True
    assert API_KEY not in reply.get_data(as_text=True)


@pytest.mark.parametrize('case', ['missing', 'malformed', 'foreign-binding', 'foreign-auth', 'actor', 'expired', 'future',
                                  'long-life', 'bool-time', 'bool-format', 'header', 'extra', 'mode', 'symlink', 'oversize', 'revoked'])
@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_private_credential_refusal_preserves_original_authority(fixed_code, monkeypatch, capsys, caplog, case):
    w = fixed_code
    secret = w.directory / 'terminal-credential.json'
    original = producer.canonical(w.control.proof)
    inputs = w.helper.read_local_inputs(w.control.paths)
    now = time.monotonic_ns()
    if case == 'missing': secret.unlink()
    elif case == 'malformed': secret.write_bytes(b'{')
    elif case == 'foreign-binding': write_credential(w, binding=dict(w.binding, container_id='e' * 64))
    elif case == 'foreign-auth': write_credential(w, authorization_sha256='f' * 64)
    elif case == 'actor': write_credential(w, actor_id='2')
    elif case == 'expired': write_credential(w, issued_ns=now - 1000, expires_ns=now - 1)
    elif case == 'future': write_credential(w, issued_ns=now + 10_000_000_000, expires_ns=now + 20_000_000_000)
    elif case == 'long-life': write_credential(w, issued_ns=now, expires_ns=now + 601_000_000_000)
    elif case == 'bool-time': write_credential(w, issued_ns=True)
    elif case == 'bool-format': write_credential(w, format=True)
    elif case == 'header': write_credential(w, api_key='a' * 30 + '\r\n')
    elif case == 'extra': write_credential(w, path='/arbitrary')
    elif case == 'mode': secret.chmod(0o644)
    elif case == 'symlink':
        other = secret.with_name('other-secret');secret.rename(other);secret.symlink_to(other)
    elif case == 'oversize': secret.write_bytes(b'x' * 4097)
    elif case == 'revoked': w.terminal_api.records.clear()
    sessions = orchestrate(w, monkeypatch)
    assert len(sessions) == 1 and not sessions[0].sealed
    admitted(w.control)
    assert not (w.directory / 'resumption-event.json').exists()
    assert producer.begin_boot_capture('true') is None
    assert producer.canonical(w.control.proof) == original
    assert w.helper.read_local_inputs(w.control.paths) == inputs
    assert all((w.directory / name).read_bytes() == raw for name, raw in w.records.items())
    assert w.control.authority.helper.AUDIT.read_bytes() == b'original managed invocation0\t--version\n'
    out = capsys.readouterr()
    assert API_KEY not in out.out + out.err + caplog.text


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_secret_echo_never_becomes_private_event(fixed_code, monkeypatch, capsys, caplog):
    w = fixed_code
    real = real_collector(w, monkeypatch)
    session = producer.begin_boot_capture('true')
    def echo(payload, deadline):
        result = real(payload, deadline)
        result['event']['terminal_api']['status']['unexpected'] = API_KEY
        return result
    monkeypatch.setattr(producer, 'collect_child', echo)
    monkeypatch.setenv('DA_PREPARATION_DATABASE_URL', 'sqlite://')
    observation = w.control.reconcile()
    fixture_boot.resume_published_boot(w.control.context, w.control.observer, observation,
        dict(observation, mode='maintenance'), capture_session=session)
    admitted(w.control)
    assert not session.sealed and not (w.directory / 'resumption-event.json').exists()
    output = capsys.readouterr()
    assert API_KEY not in output.out + output.err + caplog.text


@pytest.mark.parametrize('destination', ['same-origin', 'foreign-origin'])
def test_resumption_capture_terminal_redirect_never_forwards_credential(tmp_path, destination):
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    collector = load('redirect_collector', PREPARATION / 'playground_control_collector.py')
    received = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.path)
            self.send_response(302)
            location = '/redirected' if destination == 'same-origin' else 'http://127.0.0.1:1/redirected'
            self.send_header('Location', location)
            self.end_headers()
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True);thread.start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), collector.RefuseRedirect())
    try:
        request = urllib.request.Request('http://127.0.0.1:' + str(server.server_port) + '/api/package_update_status?request_id=x',
                                         headers={'X-API-Key': API_KEY})
        with pytest.raises(ValueError, match='redirect refused'): opener.open(request, timeout=1)
        assert received == ['/api/package_update_status?request_id=x']
    finally: server.shutdown();server.server_close()


@pytest.mark.parametrize('config', [{}, {'db': {'user': 'normal', 'password': 'password'}},
    {'db': {'host': '::1', 'user': 'user@:/% ', 'password': 'secret@:/% ', 'name': 'db@:/% '}}])
def test_resumption_capture_database_no_override_omitted_port_password_preserved(monkeypatch, config):
    from docassemble_executor.config import database_settings
    from sqlalchemy.engine import make_url
    collector = load('connection_collector', PREPARATION / 'playground_control_collector.py')
    monkeypatch.delenv('DA_PREPARATION_DATABASE_URL', raising=False)
    db = database_settings(config)
    data = producer.database_input(SimpleNamespace(db=db))
    assert data == {name: getattr(db, name) for name in ('host', 'port', 'user', 'password', 'name')}
    assert data['port'] is None
    url = collector.database_url(data)
    # Only the private transport round trip needs password-preserving rendering.
    parsed = make_url(url.render_as_string(hide_password=False))
    assert parsed.port is None and parsed.host == db.host and parsed.database == db.name
    assert parsed.username == db.user and parsed.password == db.password


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_resumption_capture_real_fallback_connection_fields_reach_child(fixed_code, monkeypatch):
    from docassemble_executor.config import database_settings
    w = fixed_code
    w.control.context.db = database_settings({'db': {'user': 'user@/%', 'password': 'secret@/%', 'name': 'db@/%'}})
    real = real_collector(w, monkeypatch)
    seen = []
    def collect(payload, deadline):
        assert payload['database'] == producer.database_input(w.control.context)
        assert payload['database']['port'] is None
        seen.append(True)
        return real(payload, deadline)
    monkeypatch.setattr(producer, 'collect_child', collect)
    monkeypatch.delenv('DA_PREPARATION_DATABASE_URL', raising=False)
    session = producer.begin_boot_capture('true')
    observation = w.control.reconcile()
    try:
        fixture_boot.resume_published_boot(w.control.context, w.control.observer, observation,
            dict(observation, mode='maintenance'), capture_session=session)
        assert session.sealed and seen == [True]
        raw = (w.directory / 'resumption-event.json').read_bytes()
        assert b'secret@/%' not in raw and API_KEY.encode() not in raw
        admitted(w.control)
    finally: session.close()


def test_resumption_capture_failed_group_kills_term_resistant_pipe_holder_after_leader_exit(tmp_path, monkeypatch):
    import signal
    code = tmp_path / 'code';code.mkdir()
    identity = tmp_path / 'descendant.json'
    script = code / 'playground_control_collector.py'
    script.write_text('''import json,os,signal,time
if os.fork() == 0:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    fields = open('/proc/self/stat').read().rsplit(')', 1)[-1].split()
    with open(%r, 'w') as out: json.dump({'pid': os.getpid(), 'start': fields[19]}, out)
    while True: time.sleep(30)
else: os._exit(0)
''' % str(identity))
    monkeypatch.setattr(producer, 'CODE', code)
    monkeypatch.setattr(producer, 'PYTHON', sys.executable)
    real_popen = subprocess.Popen
    leaders = []
    def popen(*args, **kwargs):
        child = real_popen(*args, **kwargs);leaders.append(child);return child
    monkeypatch.setattr(producer.subprocess, 'Popen', popen)
    start = time.monotonic()
    descendant = None
    try:
        with pytest.raises((TimeoutError, subprocess.TimeoutExpired)):
            producer.collect_child({'format': 1}, time.monotonic_ns() + 150_000_000)
        assert time.monotonic() - start < 1.5
        assert len(leaders) == 1 and leaders[0].returncode == 0
        descendant = json.loads(identity.read_text())
        def living():
            try: fields = Path('/proc/' + str(descendant['pid']) + '/stat').read_text().rsplit(')', 1)[-1].split()
            except FileNotFoundError: return False
            return fields[19] == descendant['start'] and fields[0] != 'Z'
        deadline = time.monotonic() + 1
        while living() and time.monotonic() < deadline: time.sleep(.01)
        assert not living(), 'TERM-resistant descendant survived failed collection'
    finally:
        # A killed mutation must not leave this test descendant running.
        if descendant is None and identity.exists(): descendant = json.loads(identity.read_text())
        if descendant is not None:
            try: os.kill(descendant['pid'], signal.SIGKILL)
            except ProcessLookupError: pass


@pytest.mark.parametrize('field,value', [('issued_ns', True), ('expires_ns', True), ('issued_ns', 101),
    ('expires_ns', 100), ('actor_id', '2'), ('api_key', 'x' * 31), ('api_key', 'x' * 33), ('api_key', 'é' * 32)])
def test_resumption_capture_credential_schema_rejects_bad_data_without_root(field, value):
    from docassemble_executor.resumption_authorization import validate_terminal_credential
    authorization = {'binding': {'run_id': 'a' * 32, 'container_id': 'b' * 64, 'source_sha256': 'c' * 64, 'zip_sha256': 'd' * 64}}
    original = {'publication': {'actor_id': '1'}}
    credential = {'format': 1, 'binding': authorization['binding'], 'authorization_sha256': 'e' * 64,
                  'actor_id': '1', 'api_key': API_KEY, 'issued_ns': 1, 'expires_ns': 200}
    validate_terminal_credential(credential, authorization, 'e' * 64, original, 100)
    credential[field] = value
    with pytest.raises(AssertionError): validate_terminal_credential(credential, authorization, 'e' * 64, original, 100)
