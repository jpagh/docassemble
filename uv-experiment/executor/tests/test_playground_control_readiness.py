"""Post-STOPPED control preflight against real controller rechecks and ingress."""
import ast
from dataclasses import replace
import hashlib
import http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest
from playground_overlay_fixture import ROOT

HELPER = ROOT / 'uv-experiment/preparation/playground_control_readiness.py'
PROOF = ROOT / 'uv-experiment/preparation/playground_install_proof.py'


def helper():
    import types
    module = types.ModuleType('control_readiness_test')
    module.__file__ = str(HELPER)
    exec(compile(HELPER.read_text(), str(HELPER), 'exec'), module.__dict__)
    return module


def proof_functions(source=None):
    nodes = [node for node in ast.parse(source or PROOF.read_text()).body if isinstance(node, ast.FunctionDef)]
    return compile(ast.Module(body=nodes, type_ignores=[]), str(PROOF), 'exec')


@pytest.fixture
def native_control(tmp_path, monkeypatch):
    from docassemble_executor import controller, roles
    from docassemble_executor.admission import Admission, start_ingress
    from docassemble_executor.journal import Journal
    from docassemble_executor.paths import ExecutorPaths
    from docassemble_executor.state import AppliedState, DesiredState

    for name in ('DA_DURABLE_WORK_STORE', 'DA_PREPARATION_DATABASE_URL', 'DA_QUALIFIED_IMAGE_BASELINE',
                 'DA_ACCEPTED_CALLER', 'UV_BINARY'):
        monkeypatch.delenv(name, raising=False)
    paths = replace(ExecutorPaths.from_env(), state_dir=tmp_path / 'state', run_dir=tmp_path / 'run',
                    status_file=tmp_path / 'status.json', journal_file=tmp_path / 'journal.json')
    paths.state_dir.mkdir()
    paths.run_dir.mkdir()
    journal = Journal()
    journal.save(paths.journal_file)
    context = controller.Context(paths, journal, DesiredState('r1', 'r1'), AppliedState('r1', 'r1'), {}, {}, None)
    saved = {name: [[str(i + 100), '1000']] for i, name in enumerate(roles.RUNTIME_ROLES + roles.INFRASTRUCTURE_ROLES)}
    saved['celery'].append(['999', '2000'])  # A qualified prefork child is part of the identity.
    checks = lambda identities: [roles.RoleCheck(name, True, 'SECRET detail', pairs) for name, pairs in identities.items()]
    controller._write_status(context, 'normal', role_checks=checks(saved))
    admission = Admission(paths.state_dir)
    admission.open(consumers=True)
    backend_calls = []

    class Backend(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def do_GET(self):
            backend_calls.append((self.command, self.path))
            body = b'<input name="csrf_token" value="token">'
            self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            backend_calls.append((self.command, self.path))
            self.rfile.read(int(self.headers.get('Content-Length', '0')))
            self.send_response(200)
            self.send_header('Content-Length', '0')
            self.end_headers()

    backend = ThreadingHTTPServer(('127.0.0.1', 0), Backend)
    ingress = start_ingress(0, backend.server_port, admission, lambda: controller.status(paths))
    servers = (backend, ingress)
    # start_ingress already owns its serving thread; only start the backend here.
    backend_thread = threading.Thread(target=backend.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
    backend_thread.start()
    monkeypatch.setattr(controller, 'load_context', lambda *args, **kwargs: context)
    monkeypatch.setattr(controller, '_web_alive', lambda *args: True)
    executor = controller.Executor(context, 'normal')
    control = SimpleNamespace(paths=paths, context=context, controller=controller, roles=roles, saved=saved,
                              checks=checks, admission=admission, executor=executor, backend_calls=backend_calls,
                              url='http://127.0.0.1:' + str(ingress.server_port))
    try:
        yield control
    finally:
        for server in servers:
            server.shutdown()
            server.server_close()
        backend_thread.join(timeout=5)


def test_control_main_waits_after_stopped_before_real_session_during_controller_recheck(native_control, monkeypatch, tmp_path):
    control = native_control
    entered, release = threading.Event(), threading.Event()
    current = {**control.saved, 'celery': sorted(control.saved['celery'] + [['1001', '3000']])}
    monkeypatch.setattr(control.roles, 'process_identities', lambda _: current)
    probe_errors = []
    def probe(_):
        entered.set()
        assert release.wait(5), 'test must release the bounded protocol observation'
        return control.checks(current)
    monkeypatch.setattr(control.roles, 'check_roles', probe)
    def monitor():
        try:
            control.executor._ensure_service()
        except BaseException as error:
            probe_errors.append(error)
    monitor_thread = threading.Thread(target=monitor)
    monitor_thread.start()
    try:
        assert entered.wait(5)
        assert control.admission.state()['mode'] == 'preparing'
        with pytest.raises(urllib.error.HTTPError) as old:
            urllib.request.urlopen(control.url + '/user/sign-in', timeout=2)
        assert old.value.code == 503  # Real old ordering, not a manufactured status double.
        old.value.read()
        old.value.close()
        assert control.backend_calls == []

        events, observed = [], []
        # RED before implementation: main reaches the same actual ingress503.
        readiness = helper() if HELPER.exists() else None
        if readiness:
            def sample(paths, deadline):
                result = readiness.collect_sample(paths, control.url)
                observed.append(result)
                if result['http']['normal_ready'] is False:
                    assert control.backend_calls == []
                    release.set()
                return result
            monkeypatch.setattr(readiness, 'bounded_sample', sample)
        class FinishedSession(Exception):
            pass
        real_build_opener = urllib.request.build_opener
        def opener(*handlers):
            inner = real_build_opener(*handlers)
            def open_request(request, timeout):
                request.full_url = control.url + urllib.parse.urlsplit(request.full_url).path
                return inner.open(request, timeout=timeout)
            return SimpleNamespace(open=open_request)
        url_module = SimpleNamespace(request=SimpleNamespace(build_opener=opener, Request=urllib.request.Request,
                                                            HTTPCookieProcessor=urllib.request.HTTPCookieProcessor),
                                     error=urllib.error, parse=urllib.parse)
        def snapshot(*_):
            events.append('session-completed')
            raise FinishedSession()
        def stop(*_):
            events.append('STOPPED')
        def preflight(*args):
            assert events[-1] == 'STOPPED'
            result = readiness.wait_for_control_ready(*args, timeout=2)
            events.append('ready')
            return result
        from contextlib import nullcontext
        monkeypatch.syspath_prepend(str(PROOF.parent))
        from playground_browser_session import BrowserRedirects
        # This test isolates readiness ordering, not browser authentication (the
        # latter has independent real-HTTP transport/authentication regressions).
        def browser_transport(request, base):
            assert request('/user/sign-in')[0] == 200
            assert request('/user/sign-in', {'csrf_token': 'token'}, form=True)[0] == 200
        namespace = dict(TIMING=None, nullcontext=nullcontext, SESSION_CREDENTIALS={},
                         BrowserRedirects=BrowserRedirects, authenticate_browser=browser_transport,
                         ROOT=tmp_path, ExecutorPaths=SimpleNamespace(from_env=lambda: control.paths),
                         os=SimpleNamespace(environ={'DA_DURABLE_WORK_STORE': '/store'}), STORE='/store',
                         capture_control_readiness=lambda *args: events.append('before-stop'),
                         stop_durable_programs=stop, wait_for_control_ready=preflight,
                         database=lambda: (None, None), Preparation=lambda *args: None, snapshot=snapshot,
                         http=SimpleNamespace(cookiejar=http.cookiejar), urllib=url_module, uuid=__import__('uuid'),
                         re=re, json=json, run=lambda _: 'PROOF_KEY=key\nREAD_KEY=read\n')
        # Preserve descriptor equality and the real session function's runtime executable.
        descriptor = tmp_path / 'descriptor'
        descriptor.touch()
        namespace['DESCRIPTOR'] = descriptor
        namespace['os'].environ['DA_QUALIFIED_IMAGE_BASELINE'] = str(descriptor)
        namespace['sys'] = sys
        exec(proof_functions(), namespace)
        namespace['run'] = lambda _: 'PROOF_KEY=' + 'K' * 32 + '\nREAD_KEY=' + 'R' * 32 + '\n'
        namespace['snapshot'] = snapshot
        with pytest.raises(FinishedSession):
            namespace['main']('control')
        assert events == ['before-stop', 'STOPPED', 'ready', 'session-completed']
        assert observed[0]['stored']['normal_ready'] is True and observed[0]['http']['normal_ready'] is False
        assert observed[0]['admission']['mode'] == 'preparing'
        assert observed[0]['ready_health'] == 400
        assert observed[0]['stored']['role_processes'] == control.saved
        assert observed[0]['current'] == current and current['celery'] != control.saved['celery']
        assert observed[-1]['http']['mode'] == 'normal' and observed[-1]['http']['normal_ready'] is True
        assert observed[-1]['ready_health'] == 200
        assert control.backend_calls == [('GET', '/user/sign-in'), ('POST', '/user/sign-in')]
    finally:
        release.set()
        monitor_thread.join(timeout=5)
    assert not monitor_thread.is_alive() and probe_errors == []


@pytest.mark.parametrize('change', ['unchanged', 'missing-child', 'replaced-start', 'new-child'])
@pytest.mark.parametrize('superseding', [None, 'draining', 'mutating', 'closed'])
def test_controller_rechecks_child_incarnations_and_preserves_superseding_closure(native_control, monkeypatch, change, superseding):
    control = native_control
    current = {name: [pair[:] for pair in pairs] for name, pairs in control.saved.items()}
    if change == 'missing-child':
        current['celery'].pop()
    elif change == 'replaced-start':
        current['celery'][-1][1] = '2001'
    elif change == 'new-child':
        current['celery'] = sorted(current['celery'] + [['1001', '3000']])
    monkeypatch.setattr(control.roles, 'process_identities', lambda _: current)
    probes = []
    def probe(_):
        probes.append(control.admission.state()['mode'])
        if superseding:
            control.admission.close('SECRET superseding detail', mode=superseding)
        return control.checks(current)
    monkeypatch.setattr(control.roles, 'check_roles', probe)
    control.executor._ensure_service()
    if change == 'unchanged':
        assert probes == [] and control.admission.state()['mode'] == 'open'
    else:
        assert probes == ['preparing']
        assert control.admission.state()['mode'] == (superseding or 'open')
        if superseding:
            with pytest.raises(urllib.error.HTTPError) as refused:
                urllib.request.urlopen(control.url + '/user/sign-in', timeout=2)
            assert refused.value.code == 503
            refused.value.read()
            refused.value.close()
            assert control.backend_calls == []
        else:
            assert control.controller.status(control.paths)['role_processes'] == current


def ready_sample(module, **changes):
    raw = dict(http={'code': 200, 'mode': 'normal', 'normal_ready': True, 'admission': {'mode': 'open', 'consumers': True}},
               stored={'mode': 'normal', 'normal_ready': True}, admission={'mode': 'open', 'consumers': True},
               current={}, ready_health=200)
    raw.update(changes)
    return module.sanitize_sample(raw)


@pytest.mark.parametrize('failure', ['preparing', 'closed', 'wrong-mode', 'health400', 'status503', 'unknown', 'timeout', 'late-ready', 'churn'])
def test_control_preflight_refuses_nonreadiness_with_one_whole_deadline_and_bounded_ring(tmp_path, monkeypatch, failure):
    module = helper()
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(module.time, 'sleep', lambda delay: setattr(clock, 'now', clock.now + delay))
    good = ready_sample(module)
    sample = ready_sample(module)
    if failure in ('preparing', 'closed', 'churn'):
        sample['http']['normal_ready'] = False
        sample['admission']['mode'] = 'preparing' if failure == 'churn' else failure
    elif failure == 'wrong-mode':
        sample['http']['mode'] = 'maintenance'
    elif failure == 'health400':
        sample['ready_health'] = 400
    elif failure == 'status503':
        sample['http']['code'] = 503
    elif failure == 'unknown':
        sample = module.sanitize_sample({})
    calls = []
    def bounded_sample(paths, deadline):
        calls.append(deadline)
        assert deadline == 1
        if failure in ('timeout', 'late-ready'):
            clock.now = deadline
            return good if failure == 'late-ready' else module.sanitize_sample({})
        if failure == 'churn' and len(calls) % 2:
            # Alternating status-ready and health-ready never make a complete predicate.
            return ready_sample(module, ready_health=400)
        return sample
    monkeypatch.setattr(module, 'bounded_sample', bounded_sample)
    with pytest.raises(RuntimeError, match='control readiness deadline') as error:
        module.wait_for_control_ready(None, tmp_path, timeout=1)
    report = json.loads((tmp_path / 'control-readiness.json').read_text())
    assert clock.now == 1 and report['outcome'] == 'deadline'
    assert 1 <= len(report['samples']) <= module.SAMPLE_LIMIT
    assert 'SECRET' not in str(error.value)
    assert report['samples'][-1]['point'] in ('after-stop', 'readiness')
    assert report['after_stop']['point'] == 'after-stop'


def test_readiness_subprocess_timeout_discards_raw_output_and_uses_remaining_deadline(tmp_path, monkeypatch):
    module = helper()
    clock = SimpleNamespace(now=2.0)
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock.now)
    def run(argv, **kwargs):
        assert kwargs['timeout'] == 0.25 and kwargs['check'] is False
        raise subprocess.TimeoutExpired(argv, 0.25, output='SECRET SQL password', stderr='SECRET argv')
    monkeypatch.setattr(module.subprocess, 'run', run)
    paths = SimpleNamespace(state_dir=tmp_path, run_dir=tmp_path, status_file=tmp_path / 'status')
    result = module.bounded_sample(paths, 2.25)
    assert result['observation'] == 'timeout'
    assert result['http']['mode'] == 'unknown' and result['current']['celery'] == 'unknown'
    assert 'SECRET' not in json.dumps(result)


def test_readiness_sanitizer_keeps_only_known_modes_booleans_pid_start_pairs_and_source_hashes():
    module = helper()
    raw = dict(http={'code': 200, 'mode': 'normal', 'normal_ready': False,
                     'admission': {'mode': 'preparing', 'detail': 'SECRET HTTP'}},
               stored={'mode': 'normal', 'normal_ready': True, 'detail': 'SECRET SQL',
                       'updated_at': 'SECRET date', 'role_processes': {'celery': [['23', '456']], 'SECRET role': [['1', '2']]}},
               admission={'mode': 'preparing', 'consumers': 'SECRET', 'detail': 'SECRET admission'},
               current={'celery': [['23', '457']], 'web': [['SECRET pid', '123']]}, ready_health=400,
               source_sha256={'controller.py': 'a' * 64, 'roles.py': 'SECRET', 'SECRET file': 'b' * 64},
               detail='SECRET', html='<html>SECRET token</html>', env={'SECRET': 'password'}, argv=['SECRET'], sql='SECRET')
    result = module.sanitize_sample(raw)
    assert result['http']['mode'] == result['stored']['mode'] == 'normal'
    assert result['http']['normal_ready'] is False and result['stored']['normal_ready'] is True
    assert result['stored']['role_processes']['celery'] == [['23', '456']]
    assert result['current']['celery'] == [['23', '457']] and result['current']['web'] == 'unknown'
    assert result['admission'] == {'mode': 'preparing', 'consumers': 'unknown'}
    assert result['source_sha256']['controller.py'] == 'a' * 64
    assert result['source_sha256']['roles.py'] == 'unknown'
    assert 'SECRET' not in json.dumps(result)
    unknown = module.sanitize_sample({'http': {'mode': 'SECRET', 'normal_ready': 1}, 'current': {'celery': []}})
    assert unknown['http']['mode'] == unknown['http']['normal_ready'] == 'unknown'
    assert unknown['current']['celery'] == [] and unknown['current']['web'] == 'unknown'
    assert module.sanitize_sample({'current': {'celery': [['1', '2']] * 129}})['current']['celery'] == 'unknown'


def test_control_readiness_collects_actual_http_stored_admission_and_fresh_identities(native_control, monkeypatch, tmp_path):
    module = helper()
    control = native_control
    monkeypatch.setattr(module.roles, 'process_identities', lambda _: control.saved)
    control.admission.prepare()
    sample = module.collect_sample(control.paths, control.url)
    assert sample['http']['mode'] == sample['stored']['mode'] == 'normal'
    assert sample['stored']['normal_ready'] is True and sample['http']['normal_ready'] is False
    assert sample['ready_health'] == 400 and sample['admission']['mode'] == 'preparing'
    assert sample['current'] == sample['stored']['role_processes'] == control.saved
    assert 'SECRET' not in json.dumps(sample)
    for name in ('controller.py', 'roles.py', 'admission.py', HELPER.name, PROOF.name):
        path = HELPER if name == HELPER.name else PROOF if name == PROOF.name else ROOT / 'uv-experiment/executor/src/docassemble_executor' / name
        assert sample['source_sha256'][name] == hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(module, 'bounded_sample', lambda *args: sample)
    module.capture_control_readiness(control.paths, tmp_path, 'before-stop')
    before = json.loads((tmp_path / 'control-readiness-before-stop.json').read_text())
    assert before['point'] == 'before-stop' and before['sample'] == sample


def test_actual_role_classifier_retains_prefork_children_and_start_times_excludes_guardian_and_probe(tmp_path):
    from docassemble_executor import roles
    proc = tmp_path / 'proc'
    def process(pid, ppid, command, start):
        directory = proc / str(pid)
        directory.mkdir(parents=True)
        (directory / 'cmdline').write_bytes(command.encode().replace(b' ', b'\0'))
        fields = ['S', str(ppid)] + ['0'] * 17 + [str(start)]
        (directory / 'stat').write_text(str(pid) + ' (SECRET comm) ' + ' '.join(fields))
    process(10, 1, 'python authority.py worker_runtime.py --kind normal SECRET', 100)
    process(11, 10, 'python worker_runtime.py --kind normal SECRET', 101)
    process(12, 11, 'python worker_runtime.py --kind normal SECRET', 102)
    process(13, 1, 'python -m docassemble_executor.role_probe SECRET', 103)
    process(14, 1, 'python authority.py role_probe SECRET', 104)
    node = next(node for node in ast.parse(Path(roles.__file__).read_text()).body if isinstance(node, ast.FunctionDef) and node.name == 'process_identities')
    namespace = dict(ExecutorPaths=object, RUNTIME_ROLES=roles.RUNTIME_ROLES, INFRASTRUCTURE_ROLES=roles.INFRASTRUCTURE_ROLES,
                     Path=lambda path: proc if path == '/proc' else Path(path))
    exec(compile(ast.Module(body=[node], type_ignores=[]), str(roles.__file__), 'exec'), namespace)
    observed = namespace['process_identities'](SimpleNamespace(run_dir=tmp_path))
    assert observed['celery'] == [['11', '101'], ['12', '102']]
    assert 'SECRET' not in json.dumps(observed)


def test_control_readiness_ring_preserves_after_stop_but_bounds_later_samples(tmp_path, monkeypatch):
    module = helper()
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(module.time, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(module.time, 'sleep', lambda delay: setattr(clock, 'now', clock.now + delay))
    monkeypatch.setattr(module, 'bounded_sample', lambda *args: module.sanitize_sample({}))
    with pytest.raises(RuntimeError, match='control readiness deadline'):
        module.wait_for_control_ready(None, tmp_path, timeout=4)
    report = json.loads((tmp_path / 'control-readiness.json').read_text())
    assert report['sample_count'] > module.SAMPLE_LIMIT
    assert len(report['samples']) == module.SAMPLE_LIMIT
    assert report['after_stop']['begin_seconds'] == 0 and report['after_stop']['point'] == 'after-stop'
    assert all(sample['point'] == 'readiness' for sample in report['samples'])


def test_actual_readiness_child_reads_only_native_ingress_and_sanitizes_stored_secrets(native_control, monkeypatch):
    module = helper()
    control = native_control
    control.admission.close('SECRET closed detail')
    actual_run = subprocess.run
    def run(argv, **kwargs):
        # Redirect only the fixture's loopback address, retaining the real child
        # collector, imports, command timeout, output parser and sanitizer.
        code = ('import runpy,sys,urllib.request; '
                'original=urllib.request.urlopen; '
                f'base={control.url!r}; '
                'urllib.request.urlopen=lambda url,**kwargs: original(url.replace("http://127.0.0.1",base),**kwargs); '
                f'sys.argv={argv[2:]!r}; '
                f'runpy.run_path({str(HELPER)!r},run_name="__main__")')
        return actual_run([sys.executable, '-B', '-c', code], **kwargs)
    monkeypatch.setattr(module.subprocess, 'run', run)
    sample = module.bounded_sample(control.paths, module.time.monotonic() + 5)
    assert sample['observation'] == 'ok'
    assert sample['stored']['normal_ready'] is True and sample['http']['normal_ready'] is False
    assert sample['admission']['mode'] == sample['http']['admission']['mode'] == 'closed'
    assert sample['ready_health'] == 400 and sample['stored']['role_processes'] == control.saved
    assert set(sample['current']) == set(control.saved)
    assert 'SECRET' not in json.dumps(sample)


@pytest.mark.parametrize('bad_stdout,exit_code', [('SECRET raw HTML', 0), ('{}', 1), ('[]', 0)])
def test_readiness_child_invalid_output_is_unknown_and_never_echoed(tmp_path, monkeypatch, bad_stdout, exit_code):
    module = helper()
    monkeypatch.setattr(module.subprocess, 'run', lambda argv, **kwargs:
                        subprocess.CompletedProcess(argv, exit_code, bad_stdout, 'SECRET stderr'))
    paths = SimpleNamespace(state_dir=tmp_path, run_dir=tmp_path, status_file=tmp_path / 'status')
    sample = module.bounded_sample(paths, module.time.monotonic() + 1)
    assert sample['http']['mode'] == sample['current']['web'] == 'unknown'
    assert 'SECRET' not in json.dumps(sample)
