"""Qualified bypass setup and tracked cancellation; fake Docker, no containers."""
import ast
import json
import subprocess
import sys
from types import SimpleNamespace
import uuid

from flask import Flask, g
import pytest

from docassemble.base.managed_preparation import Preparation
from docassemble.base.managed_requests import envelope
from playground_overlay_fixture import ROOT, WEB, load


@pytest.mark.parametrize('operation', ['add', 'update', 'remove'])
def test_unqualified_public_routine_prepare_refuses_before_candidate_or_origin(monkeypatch, operation):
    adapter = load('unqualified_bypass_adapter', WEB / 'packages/managed.py')
    service = Preparation.__new__(Preparation)
    service.tables = {'change_request': None}
    def unexpected(*args, **kwargs):
        raise AssertionError('unqualified request reached candidate/origin mutation')
    monkeypatch.setattr(service, 'prepare', unexpected)
    monkeypatch.setattr(adapter, 'capture_origin', unexpected)
    monkeypatch.setattr(adapter, 'preview_service', lambda *_: service)
    monkeypatch.setattr(adapter, 'managed_installation', lambda: True)
    app = Flask(__name__)
    def view():
        g._login_user = SimpleNamespace(is_authenticated=True, id='1')
        return adapter.preview_request(api=True)
    app.add_url_rule('/api/package_preview', view_func=view, methods=['POST'])
    response = app.test_client().post('/api/package_preview', json={
        'action': 'prepare', 'operation': operation, 'requirement': 'NeverChanged>=1',
        'idempotency_key': 'unqualified', 'restart': True})
    assert response.status_code == 409
    assert response.json == {'code': 'rejected', 'error': 'approval unsupported until publication and executor qualification'}


@pytest.mark.parametrize('setup_ok', [False, True])
def test_bypasses_provisions_baseline_before_runtime_even_with_static_complete_status(monkeypatch, tmp_path, setup_ok):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/scenarios'))
    scenario = load('qualified_bypasses', ROOT / 'uv-experiment/scenarios/bypasses.py')
    events = []
    class Docker:
        def __init__(self, evidence):
            self.setup_complete = False
        def run(self, args, **kwargs):
            events.append(('run', args))
            return subprocess.CompletedProcess(args, 0, 'certbot 5.7.0', '')
        def start(self, name, image, **kwargs):
            events.append(('start', kwargs))
            assert kwargs['env'] == {'DA_QUALIFIED_IMAGE_BASELINE': scenario.BASELINE}
        def runtime_layout(self, name):
            return SimpleNamespace(python='/protected/runtime/python')
        def exec(self, name, args, **kwargs):
            events.append(('exec', args))
            if args == [scenario.EXECUTOR, scenario.SETUP_DIR + '/image_bridge_proof.py', 'setup']:
                self.setup_complete = setup_ok
                return subprocess.CompletedProcess(args, 0 if setup_ok else 9, 'explicit setup', 'setup-refused' if not setup_ok else '')
            if scenario.SCRIPT in args:
                assert self.setup_complete
                raise RuntimeError('stop after qualified runtime admission')
            if kwargs.get('env', {}).get('DA_UV_MANAGED'):
                return subprocess.CompletedProcess(args, 75, '', 'unsupported in managed mode')
            if args[:1] == ['supervisorctl']:
                return subprocess.CompletedProcess(args, 1, 'no such process', '')
            return subprocess.CompletedProcess(args, 0, '', '')
        def read_file(self, *args):
            return 'unchanged'
        def logs(self, *args):
            return ''
        def rm(self, name):
            events.append(('rm', name))
    class Http:
        def __init__(self, *args):
            pass
        def status(self, *args):
            return 200
        def body(self, *args):
            # This inventory claim alone must never allow bypass runtime startup.
            return json.dumps({'consumer_qualification': {'complete': True,
                               'bypass_fence_proof': 'legacy-cli-intent-stale-task'}})
    monkeypatch.setattr(scenario, 'Docker', Docker)
    monkeypatch.setattr(scenario, 'ContainerHttp', Http)
    monkeypatch.setattr(scenario, 'wait', lambda predicate, *args: predicate())
    monkeypatch.setattr(sys, 'argv', ['bypasses', '--image', 'fixture', '--evidence-dir', str(tmp_path)])
    message = 'stop after qualified runtime admission' if setup_ok else 'qualified bypass setup failed'
    with pytest.raises(Exception, match=message):
        scenario.main()
    copies = [args for kind, args in events if kind == 'run' and args[:1] == ['cp']]
    assert copies == [['cp', str(scenario.PREPARATION / script), scenario.NAME + ':' + scenario.SETUP_DIR + '/' + script]
                      for script in ('image_bridge_proof.py', 'response_payload.py')]
    setup = next(index for index, (kind, args) in enumerate(events) if kind == 'exec' and args[-1:] == ['setup'])
    runtime = [index for index, (kind, args) in enumerate(events) if kind == 'exec' and scenario.SCRIPT in args]
    assert (runtime and setup < runtime[0]) if setup_ok else not runtime
    assert (tmp_path / 'qualified-setup.txt').read_text() == ('explicit setup' if setup_ok else 'explicit setupsetup-refused')
    assert events[-1] == ('rm', scenario.NAME)


@pytest.mark.parametrize('mutation', [None, 'state', 'candidate_state', 'candidate_id', 'request_id', 'attempt_id'])
def test_bypass_runtime_cancel_assertions_bind_actual_tracked_terminal_envelope(mutation):
    source = ROOT / 'uv-experiment/fixture/bypass_runtime.py'
    tree = ast.parse(source.read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'prove_api')
    assert any(isinstance(node, ast.Call) and ast.unparse(node) == 'isinstance(service, QualifiedPublication)'
               for node in ast.walk(function))
    body = next(node for node in function.body if isinstance(node, ast.With)).body
    cancel = next(index for index, node in enumerate(body) if isinstance(node, ast.Assign) and
                  isinstance(node.value, ast.Call) and ast.unparse(node.value.func) == 'client.post' and
                  any(keyword.arg == 'json' and isinstance(keyword.value, ast.Dict) and
                      "'action': 'cancel'" in ast.unparse(keyword.value) for keyword in node.value.keywords))
    assertions = []
    for node in body[cancel + 1:]:
        if not isinstance(node, ast.Assert):
            break
        assertions.append(node)
    assert len(assertions) == 5
    candidate, request_id = str(uuid.uuid4()), str(uuid.uuid4())
    payload = envelope(dict(id=request_id, candidate_id=candidate, operation='add', state='failed',
                            revision_id=None, attempt_id=None, result_digest=None, outcome=None, failure=None),
                       {'state': 'cancelled'}, {}, api=True)
    if mutation:
        payload[mutation] = {'state': 'cancelled', 'candidate_state': 'failed', 'candidate_id': str(uuid.uuid4()),
                             'request_id': str(uuid.uuid4()), 'attempt_id': 'unexpected-attempt'}[mutation]
    namespace = {'response': SimpleNamespace(status_code=200, json=payload, text=json.dumps(payload)),
                 'candidate': candidate, 'request_id': request_id}
    code = compile(ast.Module(body=assertions, type_ignores=[]), str(source), 'exec')
    if mutation:
        with pytest.raises(AssertionError):
            exec(code, namespace)
    else:
        exec(code, namespace)


@pytest.mark.parametrize('mutation', [None, 'missing-request', 'same-identity', 'state', 'candidate_state', 'attempt_id', 'id'])
def test_bypass_runtime_submission_assertions_require_queued_request_not_candidate_only(mutation):
    source = ROOT / 'uv-experiment/fixture/bypass_runtime.py'
    function = next(node for node in ast.parse(source.read_text()).body if isinstance(node, ast.FunctionDef) and node.name == 'prove_api')
    body = next(node for node in function.body if isinstance(node, ast.With)).body
    start = next(index for index, node in enumerate(body) if isinstance(node, ast.Assign) and
                 any(isinstance(target, ast.Name) and target.id == 'prepared' for target in node.targets))
    stop = next(index for index, node in enumerate(body[start + 1:], start + 1) if isinstance(node, ast.Assign) and
                any(isinstance(target, ast.Name) and target.id == 'status_path' for target in node.targets))
    statements = body[start + 1:stop]
    assert any(isinstance(node, ast.Assign) and ast.unparse(node.value) == "prepared.json['request_id']" for node in statements)
    candidate, request_id = str(uuid.uuid4()), str(uuid.uuid4())
    payload = envelope(dict(id=request_id, candidate_id=candidate, operation='add', state='queued',
                            revision_id=None, attempt_id=None, result_digest=None, outcome=None, failure=None),
                       {'state': 'queued'}, {}, api=True)
    if mutation == 'missing-request':
        del payload['request_id']
    elif mutation:
        key, value = {'same-identity': ('request_id', candidate), 'state': ('state', 'preparing'),
                      'candidate_state': ('candidate_state', 'cancelled'), 'attempt_id': ('attempt_id', 'unexpected-attempt'),
                      'id': ('id', str(uuid.uuid4()))}[mutation]
        payload[key] = value
    namespace = {'prepared': SimpleNamespace(status_code=202, json=payload, text=json.dumps(payload)), 'uuid': uuid}
    code = compile(ast.Module(body=statements, type_ignores=[]), str(source), 'exec')
    if mutation:
        with pytest.raises((AssertionError, KeyError)):
            exec(code, namespace)
    else:
        exec(code, namespace)
