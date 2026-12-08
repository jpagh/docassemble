"""Real-topology command boundaries and bounded Playground boot expectations."""
import argparse
import ast
import hashlib
import io
import json
import select as readiness
import subprocess
import urllib.error
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from playground_overlay_fixture import ROOT, load

RUNNER = ROOT / 'uv-experiment/run-playground-install-proof.py'
PROOF = ROOT / 'uv-experiment/preparation/playground_install_proof.py'
FENCE_DETAIL = 'published DB intent reconciled; runtime restart/apply/recovery remains fenced'


def runner_module(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment'))
    return load('playground_boot_runner', RUNNER)


@pytest.mark.parametrize('expected', ['normal', 'maintenance'])
def test_playground_boot_wait_accepts_only_exact_ready_or_named_fence(monkeypatch, tmp_path, expected):
    runner = runner_module(monkeypatch)
    status = (dict(mode='normal', normal_ready=True) if expected == 'normal' else
              dict(mode='maintenance', normal_ready=False, reconciliation='observed-maintenance',
                   local_receipt_bound=False, detail=FENCE_DETAIL))
    commands = []
    def run(argv, **kwargs):
        assert 0 < kwargs['timeout'] <= 15
        commands.append(argv)
        output = json.dumps(status) if argv[-1].endswith('/status.json') else ('200' if expected == 'normal' else '400')
        return subprocess.CompletedProcess(argv, 0, output, '')
    assert runner.wait_for_boot(run, tmp_path, 'disposable', 'boot', expected=expected) == status
    assert '--max-time' in commands[0] and '--max-time' in commands[1]
    saved = json.loads((tmp_path / 'boot-status.json').read_text())
    assert saved['mode'] == expected and saved['normal_ready'] is (expected == 'normal')


@pytest.mark.parametrize('failure', ['wrong-mode', 'wrong-ready', 'wrong-reconciliation', 'bound-receipt',
                                    'wrong-detail', 'healthy-endpoint', 'exec-timeout'])
def test_playground_boot_wait_is_bounded_and_captures_status_logs_ps_wchan(monkeypatch, tmp_path, failure):
    runner = runner_module(monkeypatch)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(runner.time, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(runner.time, 'sleep', lambda seconds: setattr(clock, 'now', clock.now + seconds))
    status = dict(mode='maintenance', normal_ready=False, reconciliation='observed-maintenance',
                  local_receipt_bound=False, detail=FENCE_DETAIL)
    replacements = {'wrong-mode': ('mode', 'normal'), 'wrong-ready': ('normal_ready', True),
                    'wrong-reconciliation': ('reconciliation', 'resumed-normal'),
                    'bound-receipt': ('local_receipt_bound', True), 'wrong-detail': ('detail', 'SECRET /private/path')}
    if failure in replacements:
        field, value = replacements[failure]
        status[field] = value
    deadlines = []
    def run(argv, **kwargs):
        deadlines.append(kwargs['timeout'])
        if argv[-1].endswith('/status.json'):
            if failure == 'exec-timeout':
                clock.now += kwargs['timeout']
                raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
            output = json.dumps(status)
        elif argv[-1].endswith('ready=1'):
            output = '200' if failure == 'healthy-endpoint' else '400'
        else:
            output = 'native diagnostic'
        return subprocess.CompletedProcess(argv, 0, output, '')
    with pytest.raises(RuntimeError, match='within the bounded wait') as error:
        runner.wait_for_boot(run, tmp_path, 'disposable', 'fence', expected='maintenance', timeout=5)
    assert clock.now <= 20  # Five-second whole wait plus separately bounded diagnostics.
    assert deadlines and all(0 < value <= 15 for value in deadlines)
    assert {'fence-status.json', 'fence-container.log', 'fence-procs.log', 'fence-wchan.log'} <= {p.name for p in tmp_path.iterdir()}
    assert 'SECRET' not in str(error.value) and '/private/path' not in str(error.value)


@pytest.mark.parametrize('altered', [False, True])
def test_playground_control_transfer_copies_only_identical_generated_zip(monkeypatch, tmp_path, altered):
    runner = runner_module(monkeypatch)
    material = b'original generated ZIP bytes'
    commands = []
    def run(argv):
        commands.append(argv)
        if argv[:2] == ['docker', 'cp'] and argv[2].startswith('scratch:'):
            Path(argv[3]).write_bytes(material)
        digest = hashlib.sha256(b'changed' if altered else material).hexdigest()
        return subprocess.CompletedProcess(argv, 0, digest + '  /tmp/playground-overlay-proof/Scratch26.zip', '')
    if altered:
        with pytest.raises(AssertionError, match='different ZIP bytes'):
            runner.copy_control_zip(run, tmp_path, 'scratch', 'qualified')
    else:
        runner.copy_control_zip(run, tmp_path, 'scratch', 'qualified')
        assert json.loads((tmp_path / 'control-transfer.json').read_text())['sha256'] == hashlib.sha256(material).hexdigest()
    copies = [argv for argv in commands if argv[:2] == ['docker', 'cp']]
    assert len(copies) == 2 and all('Scratch26.zip' in argv[2] and 'Scratch26.zip' in argv[3] for argv in copies)
    assert not any('playground-site' in argument or 'active.json' in argument for argv in copies for argument in argv)


def proof_function(name, namespace):
    tree = ast.parse(PROOF.read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(PROOF), 'exec'), namespace)
    return namespace[name]


@pytest.mark.parametrize('falsified', ['none', 'mode', 'normal_ready', 'reconciliation', 'local_receipt_bound',
                                      'detail', 'health', 'api', 'web-pid', 'ready-marker', 'durable'])
def test_playground_real_fence_assertion_rejects_missing_refusal_condition(tmp_path, falsified):
    descriptor = tmp_path / 'baseline.json'
    descriptor.write_text('{}')
    status = dict(mode='maintenance', normal_ready=False, reconciliation='observed-maintenance',
                  local_receipt_bound=False, detail=FENCE_DETAIL)
    env = {'DA_QUALIFIED_IMAGE_BASELINE': str(descriptor)}
    if falsified in status:
        status[falsified] = True if falsified in ('normal_ready', 'local_receipt_bound') else 'wrong'
    elif falsified == 'durable':
        env['DA_DURABLE_WORK_STORE'] = '/retained'
    elif falsified in ('web-pid', 'ready-marker'):
        (tmp_path / ('web-normal.pid' if falsified == 'web-pid' else 'ready')).touch()
    def urlopen(url, timeout):
        assert timeout == 15
        if url.endswith('/status.json'):
            code, body = 200, json.dumps(status)
        elif url.endswith('ready=1'):
            code, body = (200 if falsified == 'health' else 400), ''
        else:
            code, body = (200 if falsified == 'api' else 503), ''
        return SimpleNamespace(code=code, read=lambda: body.encode())
    saved = []
    assertion = proof_function('assert_published_fence', dict(os=SimpleNamespace(environ=env), DESCRIPTOR=descriptor,
        urllib=SimpleNamespace(request=SimpleNamespace(urlopen=urlopen), error=urllib.error), json=json,
        save=lambda *args: saved.append(args)))
    if falsified == 'none':
        assertion(SimpleNamespace(run_dir=tmp_path))
        assert saved[0][1]['no_web_authority'] is True
    else:
        with pytest.raises(AssertionError):
            assertion(SimpleNamespace(run_dir=tmp_path))
        assert saved == []


@pytest.mark.parametrize('entry', [None, 'active.json', '.staging', 'packages'])
def test_playground_independent_control_refuses_any_overlay_state(tmp_path, entry):
    assertion = proof_function('assert_no_overlay_state', {'SITE': tmp_path})
    if entry:
        (tmp_path / entry).touch()
        with pytest.raises(AssertionError, match='no overlay state'):
            assertion()
    else:
        assertion()


def execute_proof_entrypoint(source, namespace, main=None):
    tree = ast.parse(source)
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
    entrypoint = next(node for node in tree.body if isinstance(node, ast.If) and
                      ast.unparse(node.test) == "__name__ == '__main__'")
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(PROOF), 'exec'), namespace)
    if main is not None:
        namespace['main'] = main
    exec(compile(ast.Module(body=[entrypoint], type_ignores=[]), str(PROOF), 'exec'), namespace)


def entrypoint_namespace(tmp_path, monkeypatch, stage, *, ready='', exit_code=1):
    paths = SimpleNamespace(run_dir=tmp_path / 'run')
    paths.run_dir.mkdir()
    calls = []
    witness = SimpleNamespace(stdout=io.StringIO(ready or ''))
    witness.terminate = lambda: calls.append(('terminate',))
    def wait(timeout):
        calls.append(('wait', timeout))
        return exit_code
    witness.wait = wait
    def popen(argv, **kwargs):
        assert argv == ['/executor/python', str(PROOF.with_name('playground_exec_witness.py')),
                        str(tmp_path / 'witness' / (stage + '.jsonl'))]
        assert kwargs == {'stdout': subprocess.PIPE, 'text': True}
        calls.append(('witness',))
        return witness
    def select(read, write, error, timeout):
        assert read == [witness.stdout] and write == error == [] and timeout == 10
        return ([] if ready is None else read, [], [])
    monkeypatch.setattr(readiness, 'select', select)
    namespace = dict(__name__='__main__', __file__=str(PROOF),
        ROOT=tmp_path, WITNESS=tmp_path / 'witness', WITNESS_FILE=None,
        TIMING=None, SESSION_CREDENTIALS={}, STAGES={}, argparse=argparse, ControlTiming=lambda _: nullcontext(), nullcontext=nullcontext,
        Path=Path, json=json, json_response_payload=lambda data: data,
        sys=SimpleNamespace(executable='/executor/python', argv=[str(PROOF), stage]),
        subprocess=SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE),
        ExecutorPaths=SimpleNamespace(from_env=lambda: paths))
    return namespace, calls


@pytest.mark.parametrize('falsified', ['none', 'mode', 'normal_ready', 'reconciliation', 'local_receipt_bound',
                                      'detail', 'health', 'api', 'web-pid', 'ready-marker', 'durable'])
def test_playground_fence_entrypoint_runs_real_assertions_without_normal_web_witness(tmp_path, monkeypatch, falsified):
    namespace, witness_calls = entrypoint_namespace(tmp_path, monkeypatch, 'fence')
    descriptor = tmp_path / 'baseline.json'
    descriptor.write_text('{}')
    env = {'DA_QUALIFIED_IMAGE_BASELINE': str(descriptor)}
    status = dict(mode='maintenance', normal_ready=False, reconciliation='observed-maintenance',
                  local_receipt_bound=False, detail=FENCE_DETAIL)
    if falsified in status:
        status[falsified] = True if falsified in ('normal_ready', 'local_receipt_bound') else 'wrong'
    elif falsified == 'durable':
        env['DA_DURABLE_WORK_STORE'] = '/retained'
    elif falsified in ('web-pid', 'ready-marker'):
        (tmp_path / 'run' / ('web-normal.pid' if falsified == 'web-pid' else 'ready')).touch()
    requests = []
    def urlopen(url, timeout):
        assert timeout == 15
        requests.append(url)
        if url.endswith('/status.json'):
            code, body = 200, json.dumps(status)
        elif url.endswith('ready=1'):
            code, body = (200 if falsified == 'health' else 400), ''
        else:
            code, body = (200 if falsified == 'api' else 503), ''
        return SimpleNamespace(code=code, read=lambda: body.encode())
    namespace.update(os=SimpleNamespace(environ=env), DESCRIPTOR=descriptor,
        urllib=SimpleNamespace(request=SimpleNamespace(urlopen=urlopen), error=urllib.error))
    if falsified == 'none':
        # Execute the real main('fence'), assertion function and result writer.
        execute_proof_entrypoint(PROOF.read_text(), namespace)
        assert requests == ['http://127.0.0.1/status.json', 'http://127.0.0.1/health_check?ready=1',
                            'http://127.0.0.1/api/package']
        assert json.loads((tmp_path / 'fence-result.json').read_text()) == dict(
            passed=True, no_web_authority=True, **status)
    else:
        with pytest.raises(AssertionError):
            execute_proof_entrypoint(PROOF.read_text(), namespace)
        assert not (tmp_path / 'fence-result.json').exists()
    assert witness_calls == []
    assert not (tmp_path / 'witness').exists()
    assert not (tmp_path / 'fence-root-execs.json').exists()


NORMAL_WITNESS_STAGES = ('disabled', 'unconfigured', 'unsafe', 'install', 'restart',
                         'qualified-disabled', 'control', 'control-checkpoint', 'control-restart')


@pytest.mark.parametrize('stage', NORMAL_WITNESS_STAGES)
@pytest.mark.parametrize('ready,exit_code,message', [
    (None, 0, 'root exec witness did not start'), ('', 0, 'root exec witness unavailable'),
    ('', 1, 'root exec witness failed'), ('READY\n', 1, 'root exec witness failed')])
def test_playground_normal_entrypoint_retains_fail_closed_witness(tmp_path, monkeypatch, stage, ready, exit_code, message):
    namespace, witness_calls = entrypoint_namespace(tmp_path, monkeypatch, stage, ready=ready, exit_code=exit_code)
    body_calls = []
    with pytest.raises(AssertionError, match=message):
        execute_proof_entrypoint(PROOF.read_text(), namespace, main=lambda value: body_calls.append(value))
    assert body_calls == ([stage] if ready else [])
    assert witness_calls == [('witness',), ('terminate',), ('wait', 10)]


@pytest.mark.parametrize('stage', NORMAL_WITNESS_STAGES)
def test_playground_normal_entrypoint_captures_root_witness_after_body(tmp_path, monkeypatch, stage):
    namespace, witness_calls = entrypoint_namespace(tmp_path, monkeypatch, stage, ready='READY\n', exit_code=0)
    observed = {'witness_uid': 0, 'argv': ['uv', 'pip', 'install'], 'exit': 0}
    def main(value):
        assert value == stage and witness_calls == [('witness',)]
        namespace['WITNESS_FILE'].write_text(json.dumps(observed) + '\n')
    execute_proof_entrypoint(PROOF.read_text(), namespace, main=main)
    assert witness_calls == [('witness',), ('terminate',), ('wait', 10)]
    assert json.loads((tmp_path / (stage + '-root-execs.json')).read_text()) == [observed]


def test_playground_entrypoint_regression_discriminates_install_witness_bypass(tmp_path, monkeypatch):
    source = PROOF.read_text()
    fence_branch = """    if stage == 'fence':
        # Maintenance deliberately has no normal web process to observe.
        main('fence')
        return
"""
    bypass_branch = fence_branch.replace("stage == 'fence'", "stage in ('fence', 'install')").replace(
        "main('fence')", 'main(stage)')
    assert source.count(fence_branch) == 1
    changed = source.replace(fence_branch, bypass_branch, 1)
    assert changed.count(bypass_branch) == 1 and fence_branch not in changed
    assert changed.replace(bypass_branch, fence_branch, 1) == source
    execute = next(node for node in ast.parse(changed).body
                   if isinstance(node, ast.FunctionDef) and node.name == 'execute')
    assert ast.unparse(execute.body[1].test) == "stage in ('fence', 'install')"
    assert ast.unparse(execute.body[1].body[0]) == 'main(stage)'
    namespace, witness_calls = entrypoint_namespace(tmp_path, monkeypatch, 'install')
    body_calls = []
    # In-memory source execution cannot load stale bytecode. Bypassing the
    # witness must make the refusal regression itself fail (DID NOT RAISE).
    with pytest.raises(pytest.fail.Exception, match='DID NOT RAISE'):
        with pytest.raises(AssertionError, match='root exec witness failed'):
            execute_proof_entrypoint(changed, namespace, main=lambda stage: body_calls.append(stage))
    assert witness_calls == [] and body_calls == ['install']


def test_playground_zip_control_uses_privileged_ingress_not_registry_runuser_dispatch():
    command = proof_function('control_preparation_command', dict(sys=SimpleNamespace(executable='/executor/python'),
        os=SimpleNamespace(environ={'DA_EXECUTOR_ARTIFACT_ROOT': '/worker/artifacts'}), STORE=Path('/retained'),
        DESCRIPTOR=Path('/qualified/baseline.json')))()
    assert command[:3] == ['/executor/python', '-m', 'docassemble_executor.preparation_poller']
    assert command[command.index('--artifact-root') + 1] == '/worker/artifacts'
    assert '--once' in command and 'runuser' not in command


@pytest.mark.parametrize('field,value', [
    ('reconciliation', 'observed-maintenance'), ('local_receipt_bound', False),
    ('normal_ready', False), ('runtime_kind', 'unknown'),
])
def test_playground_control_resumption_rejects_falsified_health_binding(published_control, field, value):
    published_control.resume()
    published_control.readback(True)
    status = json.loads(published_control.request('/status.json')[1])
    status[field] = value
    published_control.write(status)
    with pytest.raises(AssertionError):
        published_control.readback(True)


# The old resumption checks now cross the fresh selected SQL graph, not public
# control-result JSON. Reuse actual graph/receipt fixtures, never fake identity decisions.
import test_playground_control_authority as control_authority_tests
import test_playground_control_readback as control_readback_tests

published_control = control_readback_tests.published_control
authority = control_authority_tests.authority
authority_check = control_authority_tests.check
mutate = control_authority_tests.mutate


@pytest.mark.parametrize('field,value', [('actor', 'anonymous'), ('attempt-set', 're-applied'),
    ('request_id', 'wrong-request'), ('candidate_id', 'wrong-candidate'), ('result_digest', 'wrong-digest'),
    ('attempt_id', 're-applied'), ('revision_id', 'other-revision')])
def test_playground_control_resumption_rejects_falsified_binding_or_reapply(authority, field, value):
    control_authority_tests.prepare_restart(authority)
    authority_check(authority, restart=True)
    if field == 'actor':
        mutate(authority, 'change_request', ['actor_id'], value)
    elif field == 'attempt-set':
        authority.expected['attempt_ids'] = [value]
    else:
        authority.applied[field] = value
    with pytest.raises(AssertionError):
        authority_check(authority, restart=True)
