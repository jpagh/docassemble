"""Qualification regressions at the candidate/request wire and restart boundary."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

from flask import Flask, g
import pytest

from docassemble.base.managed_preparation import Preparation
from docassemble.base.managed_json import json_response_payload
from docassemble.base.managed_requests import envelope
from playground_overlay_fixture import ROOT, WEB, load


@pytest.mark.parametrize('state', ['queued', 'ready', 'published'])
def test_preparation_status_and_request_publication_digest_timestamp_json_round_trip(monkeypatch, state):
    now = datetime(2026, 10, 23, 8, 31, 47, 123456, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    candidate = dict(state=state, ready_at=None if state == 'queued' else now,
        expires_at=None if state == 'queued' else now + timedelta(minutes=5),
        result_digest='digest', operation='add', inputs={'requirement': {'declaration': 'Example'}, 'contributions': []})
    environment = dict(desired_revision_id='baseline', runtime_generation=1,
                       snapshot={'runtime': {'kind': 'normal'}})
    @contextmanager
    def begin():
        yield None
    service = Preparation.__new__(Preparation)
    service.engine = SimpleNamespace(begin=begin)
    for name, function in {
        '_environment': lambda _: environment, '_candidate': lambda *_: candidate,
        '_authorize': lambda *_: None, '_now': lambda _: now,
        '_fresh': lambda *_: False, '_config_drift': lambda *_: {},
    }.items():
        monkeypatch.setattr(service, name, function)
    status = service.status('actor', 'candidate', read_only=True)
    row = dict(id='request', candidate_id='candidate', operation='add', state='applying' if state == 'published' else state,
        revision_id='revision' if state == 'published' else None, attempt_id=None,
        result_digest='digest', outcome=None, failure=None)
    response = envelope(row, status, {}, api=True)
    for field in ('ready_at', 'expires_at'):
        assert status[field] is candidate[field] and response[field] is candidate[field]
    if state != 'queued':
        assert status['ready_at'] >= now
        assert (status['expires_at'] - status['ready_at']).total_seconds() == 300
    # Keep typed nested values through the real HTTP and proof evidence boundaries.
    response['request_publication_digest'] = {'timestamps': [now, None, (now,)]}
    adapter = load('timestamp_response_adapter', WEB / 'packages/managed.py')
    app = Flask(__name__)
    monkeypatch.setattr(adapter, 'managed_installation', lambda: True)
    monkeypatch.setattr(adapter, 'preview_service', lambda *_: service)
    from docassemble.base import managed_requests
    monkeypatch.setattr(managed_requests, 'ManagedRequests', lambda *_:
                        SimpleNamespace(status=lambda *_args, **_kwargs: response))
    def view():
        g._login_user = SimpleNamespace(is_authenticated=True, id='actor')
        return adapter.preview_request(api=True)
    app.add_url_rule('/api/package_preview', view_func=view)
    reply = app.test_client().get('/api/package_preview?request_id=00000000-0000-0000-0000-000000000001')
    assert reply.status_code == 200
    decoded = json.loads(reply.get_data(as_text=True))
    proof = load('timestamp_proof_response', ROOT / 'uv-experiment/preparation/response_payload.py')
    assert proof.json_response_payload is adapter.json_response_payload is json_response_payload
    evidence = json.loads(json.dumps(proof.json_response_payload({'request_publication_digest': response})))
    assert evidence['request_publication_digest'] == decoded
    assert decoded['request_publication_digest']['timestamps'] == [now.isoformat(), None, [now.isoformat()]]
    assert response['request_publication_digest']['timestamps'][0] is now
    for field in ('ready_at', 'expires_at'):
        if state == 'queued':
            assert decoded[field] is None
        else:
            parsed = datetime.fromisoformat(decoded[field])
            assert parsed.utcoffset() is not None
            assert parsed == candidate[field] and parsed.microsecond == candidate[field].microsecond
    assert decoded['request_id'] == 'request' and decoded['candidate_id'] == 'candidate'


@pytest.mark.parametrize('proof', ['image_bridge_proof', 'continuous_work_proof', 'registry_changes_image_proof',
                                  'core_upgrade_image_proof', 'legacy_adoption_image_proof', 'playground_install_proof'])
def test_proof_evidence_save_uses_http_serializer_without_mutating_typed_values(tmp_path, proof):
    import ast
    path = ROOT / 'uv-experiment/preparation' / (proof + '.py')
    save = next(node for node in ast.parse(path.read_text()).body if isinstance(node, ast.FunctionDef) and node.name == 'save')
    adapter = load('proof_save_adapter', WEB / 'packages/managed.py')
    namespace = {'ROOT': tmp_path, 'json': json, 'json_response_payload': adapter.json_response_payload}
    exec(compile(ast.Module(body=[save], type_ignores=[]), str(path), 'exec'), namespace)
    now = datetime(2026, 10, 23, 8, 31, 47, 123456, tzinfo=timezone(timedelta(hours=-5)))
    typed = {'request_publication_digest': {'ready_at': now, 'expires_at': now + timedelta(seconds=300),
                                          'nested': [None, (now,)]}}
    namespace['save']('status.json', typed)
    decoded = json.loads((tmp_path / 'status.json').read_text())['request_publication_digest']
    assert decoded['ready_at'] == now.isoformat() and decoded['expires_at'] == (now + timedelta(seconds=300)).isoformat()
    assert decoded['nested'] == [None, [now.isoformat()]]
    assert typed['request_publication_digest']['ready_at'] is now


@pytest.mark.parametrize('path,literal', [
    ('preparation/git_install_proof.py', "json_response_payload(published)"),
    ('preparation/config_publication_proof.py', "json_response_payload(evidence)"),
    ('preparation/installation_proof.py', "json_response_payload(publisher.publication_status"),
    ('preparation/image_migration_proof.py', "json_response_payload(document)"),
    ('preparation/boot_observation_proof.py', "json_response_payload(status)"),
    ('preparation/core_recovery_retry_proof.py', "json_response_payload(retry)"),
    ('preparation/recovery_repair_proof.py', "json_response_payload(projection)"),
])
def test_direct_service_proof_json_exports_keep_shared_adapter(path, literal):
    import ast
    source = ROOT / 'uv-experiment' / path
    calls = [ast.unparse(node) for node in ast.walk(ast.parse(source.read_text())) if isinstance(node, ast.Call) and
             isinstance(node.func, ast.Attribute) and ast.unparse(node.func) == 'json.dumps']
    assert any(literal in call for call in calls), str(source)
    if path.endswith('git_install_proof.py'):
        assert "isinstance(published[field], datetime)" in source.read_text()
        assert "(published['expires_at'] - published['ready_at']).total_seconds() == 300" in source.read_text()


@pytest.mark.parametrize('proof', ['direct_url_proof', 'source_qualification_proof'])
@pytest.mark.parametrize('bad_field', [None, 'request_id', 'candidate_id', 'result_digest', 'revision_id', 'attempt_id'])
def test_request_publication_identity_projection_is_exactly_five_strings(proof, bad_field):
    import ast
    path = ROOT / 'uv-experiment/preparation' / (proof + '.py')
    nodes = list(ast.walk(ast.parse(path.read_text())))
    assignment = next(node for node in nodes if isinstance(node, ast.Assign) and
                      any(isinstance(target, ast.Name) and target.id == 'projection' for target in node.targets))
    guard = next(node for node in nodes if isinstance(node, ast.Assert) and
                 ast.unparse(node.test) == 'all((isinstance(value, str) for value in projection.values()))')
    expected = {'request_id', 'candidate_id', 'result_digest', 'revision_id', 'attempt_id'}
    now = datetime(2026, 10, 23, tzinfo=timezone.utc)
    published = {key: key for key in expected}
    published.update(ready_at=now, expires_at=now + timedelta(seconds=300))
    namespace = {'published': published}
    code = compile(ast.Module(body=[assignment, guard], type_ignores=[]), str(path), 'exec')
    if bad_field:
        published[bad_field] = now
        with pytest.raises(AssertionError):
            exec(code, namespace)
    else:
        exec(code, namespace)
        projection = namespace['projection']
        assert set(projection) == expected and all(isinstance(value, str) for value in projection.values())
        assert published['ready_at'] is now


def test_published_boot_runner_status_export_is_already_http_json_native():
    import ast
    tree = ast.parse((ROOT / 'uv-experiment/run-published-boot-proof.py').read_text())
    assignments = [node for node in ast.walk(tree) if isinstance(node, ast.Assign) and
                   any(isinstance(target, ast.Name) and target.id == 'status' for target in node.targets)]
    assert len(assignments) == 1 and ast.unparse(assignments[0].value) == 'json.loads(result.stdout)'
    assert not any(isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name) and
                   node.value.id == 'status' and isinstance(node.ctx, ast.Store) for node in ast.walk(tree))
    # The host runner stays stdlib-only: HTTP JSON decoding cannot yield a datetime.
    assert not any(isinstance(node, ast.ImportFrom) and node.module == 'preparation.response_payload' for node in tree.body)


def test_all_status_http_json_exits_use_shared_recursive_serializer():
    import ast
    tree = ast.parse((WEB / 'packages/managed.py').read_text())
    response = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'preview_request')
    calls = [node for node in ast.walk(response) if isinstance(node, ast.Call) and
             isinstance(node.func, ast.Name) and node.func.id == 'jsonify' and node.args]
    assert len(calls) == 6
    for node in calls:
        assert isinstance(node.args[0], ast.Call) and ast.unparse(node.args[0].func) == 'json_response_payload'


def test_managed_service_returns_never_preconvert_datetimes_to_iso_strings():
    import ast
    paths = list((ROOT / 'docassemble_base/docassemble/base').glob('managed_*.py'))
    paths += list((WEB / 'packages').glob('managed_*.py'))
    # managed_json is the explicit response boundary, not a typed service module.
    for path in paths:
        if path.name == 'managed_json.py':
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Return):
                assert not any(isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute) and
                               child.func.attr == 'isoformat' for child in ast.walk(node)), str(path) + ':' + str(node.lineno)


@pytest.mark.parametrize('method,path', [('POST', '/api/package_preview'), ('DELETE', '/api/package'),
                                        ('POST', '/package_preview/<path:identity>')])
def test_restart_required_identifies_only_server_route_and_method(monkeypatch, method, path):
    adapter = load('restart_response_adapter', WEB / 'packages/managed.py')
    app = Flask(__name__)
    app.secret_key = 'test'
    monkeypatch.setattr(adapter, 'managed_installation', lambda: True)
    monkeypatch.setattr(adapter, 'preview_service', lambda *_: SimpleNamespace(tables={'change_request': None}))
    def view(**kwargs):
        g._login_user = SimpleNamespace(is_authenticated=True, id=2)
        return adapter.preview_request()
    app.add_url_rule(path, view_func=view, methods=[method])
    actual_path = path.replace('<path:identity>', 'secret-user-path')
    reply = app.test_client().open(actual_path + '?key=secret-query', method=method,
        json={'restart': False, 'requirement': 'secret-body', 'action': 'prepare'},
        headers={'Authorization': 'Basic secret-credential'})
    assert reply.status_code == 409 and reply.json['code'] == 'restart-required'
    assert reply.json['error'] == method + ' ' + path + ': ' + adapter.RESTART_REQUIRED
    assert not any(value in reply.json['error'] for value in ('secret-user-path', 'secret-query', 'secret-body', 'secret-credential'))
