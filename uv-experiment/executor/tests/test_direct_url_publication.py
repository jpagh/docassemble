"""Standalone direct URL publication keeps the real retained-store policy."""
import ast
from contextlib import nullcontext
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import Boolean, Column, JSON, MetaData, Table, Text, create_engine, event

from docassemble.base.managed_publication import Publication
from playground_overlay_fixture import load

PROOFS = Path(__file__).resolve().parents[2] / 'preparation'


@pytest.mark.parametrize('inherited', [None, '/var/lib/docassemble-build/artifacts'])
@pytest.mark.parametrize('exceptional_exit', [False, True])
def test_direct_url_standalone_artifact_store_pins_exact_publication_root_and_restores(monkeypatch, tmp_path,
                                                                                     inherited, exceptional_exit):
    proof = load('direct_url_store_regression', PROOFS / 'direct_url_proof.py')
    key = 'DA_EXECUTOR_ARTIFACT_ROOT'
    monkeypatch.delenv('DA_MANAGED_WEB_SECRET_ROOT', raising=False)
    if inherited is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, inherited)
    store, reference = tmp_path / 'artifacts', 'a' * 64
    candidate = {'inputs': {}}
    row = {'path': str(store / reference)}
    # The image root rejects correctly named bytes in a different temporary store.
    assert Publication._artifact_material_matches(candidate, row, reference) is (inherited is None)
    expected_exception = pytest.raises(RuntimeError, match='proof interrupted') if exceptional_exit else nullcontext()
    with expected_exception:
        with proof.standalone_artifact_store(store):
            assert Publication._artifact_material_matches(candidate, row, reference)
            assert proof.os.environ[key] == str(store)
            assert not Publication._artifact_material_matches(candidate, {'path': str(tmp_path / reference)}, reference)
            assert not Publication._artifact_material_matches(candidate, row, 'b' * 64)
            if exceptional_exit:
                raise RuntimeError('proof interrupted')
    assert proof.os.environ.get(key) == inherited
    assert (key in proof.os.environ) is (inherited is not None)


def require_scoped_direct_request_store(source):
    tree = ast.parse(source)
    driver = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'tracked_direct_changes')
    scope = next(node for node in ast.walk(driver) if isinstance(node, ast.With) and any(
        isinstance(item.context_expr, ast.Call) and isinstance(item.context_expr.func, ast.Name)
        and item.context_expr.func.id == 'standalone_artifact_store'
        and ast.unparse(item.context_expr.args[0]) == 'store' for item in node.items))
    calls = [node for node in ast.walk(scope) if isinstance(node, ast.Call)]
    assert any(isinstance(node.func, ast.Attribute) and node.func.attr == 'build' for node in calls)
    assert any(isinstance(node.func, ast.Attribute) and node.func.attr == 'register_material' for node in calls)
    assert any(isinstance(node.func, ast.Name) and node.func.id == 'continue_request' for node in calls)
    assertions = [ast.unparse(node.test) for node in ast.walk(scope) if isinstance(node, ast.Assert)]
    assert 'claim is not None and claim.candidate_id == candidate' in assertions
    assert "published['candidate_id'] == candidate" in assertions


def test_direct_url_tracked_driver_scopes_build_registration_and_continuation_to_same_store():
    source = (PROOFS / 'direct_url_proof.py').read_text()
    require_scoped_direct_request_store(source)
    mutant = source.replace('with standalone_artifact_store(store):', 'with nullcontext():')
    assert mutant != source
    with pytest.raises(StopIteration):
        require_scoped_direct_request_store(mutant)


@pytest.mark.parametrize('case,expected', [
    ('root-mismatch', (1, 1, 1, 0, True, False)),
    ('wrong-candidate', (0, 0, 0, 0, True, False)),
    ('unusable', (1, 0, 1, 0, True, False)),
    ('deleted', (0, 0, 0, 0, False, False)),
    ('wrong-digest', (1, 1, 0, 0, False, False)),
    ('correct', (1, 1, 1, 1, True, True)),
    ('duplicate', (2, 2, 2, 2, True, True)),
])
def test_request_proof_retained_artifact_diagnostics_distinguish_identity_usability_and_root(monkeypatch, tmp_path,
                                                                                         case, expected):
    helper = load('request_retention_regression', PROOFS / 'request_proof.py')
    metadata = MetaData()
    candidates = Table('candidate', metadata, Column('id', Text, primary_key=True),
                       Column('inputs', JSON), Column('result', JSON))
    material = Table('candidate_material', metadata, Column('id', Text, primary_key=True),
                     Column('candidate_id', Text), Column('path', Text), Column('usable', Boolean), Column('deleted', Boolean))
    engine = create_engine('sqlite://')
    metadata.create_all(engine)
    candidate_id, reference = 'private-candidate-identity', 'a' * 64
    store = tmp_path / 'private-worker-root'
    monkeypatch.setenv('DA_EXECUTOR_ARTIFACT_ROOT', str(store))
    monkeypatch.delenv('DA_MANAGED_WEB_SECRET_ROOT', raising=False)
    path = str((tmp_path / 'other-store' if case == 'root-mismatch' else store) /
               ('b' * 64 if case == 'wrong-digest' else reference))
    row = dict(id='private-material-identity', candidate_id='different-candidate' if case == 'wrong-candidate' else candidate_id,
               path=path, usable=case != 'unusable', deleted=case == 'deleted')
    with engine.begin() as connection:
        connection.execute(candidates.insert().values(id=candidate_id, inputs={}, result={
            'direct_sources': {'private-package-name': {'digest': reference}}}))
        connection.execute(material.insert().values(**row))
        if case == 'duplicate':
            connection.execute(material.insert().values(**dict(row, id='duplicate-material-identity')))
    statements = []
    event.listen(engine, 'before_cursor_execute', lambda connection, cursor, statement, parameters, context, executemany:
                 statements.append(statement))
    try:
        service = SimpleNamespace(engine=engine, tables={'candidate': candidates, 'candidate_material': material})
        counts = helper.retained_artifact_diagnostics(service, candidate_id)
        assert counts == [dict(zip(('candidate_rows', 'retained_rows', 'candidate_digest_rows', 'matching_rows',
                                   'any_candidate_has_digest', 'worker_root_matches'), expected))]
        encoded = json.dumps(counts)
        if case == 'root-mismatch':
            published = dict(request_id='private-request-identity', candidate_id=candidate_id, state='failed',
                             publication=None, failure={'code': 'rejected', 'error': 'retained direct artifact unavailable',
                                                        'http_status': 409})
            requests = SimpleNamespace(discover=lambda: ['private-request-identity'], claim=lambda _: object(),
                                       status=lambda *_: published)
            monkeypatch.setattr(helper, 'ManagedRequests', lambda _: requests)
            runtime = SimpleNamespace(continue_claim=lambda *_: None, live_api_permission=lambda *_: True)
            monkeypatch.setattr(helper.importlib.util, 'module_from_spec', lambda _: runtime)
            monkeypatch.setattr(helper.importlib.util, 'spec_from_file_location', lambda *_:
                                SimpleNamespace(loader=SimpleNamespace(exec_module=lambda _: None)))
            with pytest.raises(AssertionError) as failure:
                helper.continue_request(service, 'actor', 'private-request-identity')
            assert 'retained_artifacts=' + repr(counts) in str(failure.value)
            assert 'retained direct artifact unavailable' in str(failure.value)
            encoded += str(failure.value)
            assert 'private-request-identity' not in encoded
        assert statements and all(statement.lstrip().startswith('SELECT') for statement in statements)
        for private in (candidate_id, reference, row['id'], path, 'private-package-name'):
            assert private not in encoded
    finally:
        engine.dispose()


def test_request_proof_non_direct_or_incomplete_test_response_has_no_artifact_diagnostics():
    helper = load('request_retention_empty_regression', PROOFS / 'request_proof.py')
    assert helper.retained_artifact_diagnostics(object(), None) == []
    assert helper.retained_artifact_diagnostics(object(), 'candidate') == []
