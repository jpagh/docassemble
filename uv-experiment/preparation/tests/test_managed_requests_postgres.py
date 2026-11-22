"""Request-source fault proofs on real SQL; internal publishers remain explicit."""
import importlib.util
import os
from pathlib import Path
import uuid

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError

from docassemble.base.managed_preparation import PreparationError
from docassemble.base.managed_requests import ManagedRequests, verify_context
from docassemble_executor.request_continuation import trusted_receipt_uids
from test_preparation_postgres import protocol, result  # noqa: F401
from test_publication_writers_postgres import publisher, adapter  # noqa: F401

SECRET = 'request-test-secret'


def runtime_module():
    path = Path(__file__).resolve().parents[3] / 'docassemble_webapp/docassemble/webapp/packages/managed_requests.py'
    spec = importlib.util.spec_from_file_location('request_runtime', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def submitted(service, **options):
    requests = ManagedRequests(service)
    request_id = requests.submit('2', 'newpkg==1.0', 'one-step', secret=SECRET,
                                 origin={'mode': 'browser'}, **options)
    with service.engine.connect() as connection:
        row = dict(connection.execute(select(requests.table).where(requests.table.c.id == request_id)).mappings().one())
    return requests, row


def ready(service, row):
    claim = service.claim(row['candidate_id'])
    assert service.publish_ready(claim, result(claim))
    service.worker_exited(claim.worker_id)


def test_request_written_before_candidate_atomically(publisher):  # noqa: F811
    requests, row = submitted(publisher)
    assert row['state'] == 'queued'
    assert publisher.status('2', row['candidate_id'])['state'] == 'queued'
    assert requests.submit('2', 'newpkg==1.0', 'one-step', secret=SECRET,
                           origin={'mode': 'browser'}) == row['id']
    with pytest.raises(PreparationError, match='idempotency key body mismatch'):
        requests.submit('2', 'otherpkg', 'one-step', secret=SECRET, origin={'mode': 'browser'})
    assert requests.status('2', row['id'])['attempt_id'] is None


def test_request_status_json_timestamps_round_trip_from_sql(publisher):  # noqa: F811
    import json
    from datetime import datetime
    from flask import Flask, jsonify
    requests, row = submitted(publisher)
    queued = requests.status('2', row['id'], api=True)
    assert queued['ready_at'] is None and queued['expires_at'] is None
    ready(publisher, row)
    status = requests.status('2', row['id'], api=True)
    with publisher.engine.connect() as connection:
        candidate = publisher._candidate(connection, row['candidate_id'])
    for field in ('ready_at', 'expires_at'):
        assert isinstance(status[field], datetime) and status[field] == candidate[field]
        assert status[field].utcoffset() is not None
    runtime_module().continue_claim(publisher, requests.claim(row['id']), SECRET, lambda *_: True)
    published = requests.status('2', row['id'], api=True)
    for field in ('ready_at', 'expires_at'):
        assert isinstance(published[field], datetime) and published[field] == candidate[field]
    payload = {'request_publication_digest': published}
    with Flask(__name__).app_context():
        http = jsonify(adapter.json_response_payload(payload)).json
    decoded = json.loads(json.dumps(adapter.json_response_payload(payload)))['request_publication_digest']
    assert http['request_publication_digest'] == decoded
    assert decoded['request_id'] == row['id'] and decoded['state'] == 'applying'
    for field in ('ready_at', 'expires_at'):
        assert datetime.fromisoformat(decoded[field]) == candidate[field]


def test_request_write_ahead_rolls_back_with_candidate(publisher, monkeypatch):  # noqa: F811
    original = publisher._allocate_candidate
    def crash(*args):
        original(*args)
        raise RuntimeError('injected before candidate insertion')
    monkeypatch.setattr(publisher, '_allocate_candidate', crash)
    with pytest.raises(RuntimeError):
        submitted(publisher)
    with publisher.engine.connect() as connection:
        assert not list(connection.scalars(select(publisher.tables['change_request'].c.id)))
        assert not list(connection.scalars(select(publisher.tables['candidate'].c.id)))


def test_request_single_submission_publishes_exact_human_audit(publisher):  # noqa: F811
    requests, row = submitted(publisher)
    ready(publisher, row)
    assert requests.discover() == [row['id']]
    claim = requests.claim(row['id'])
    assert claim is not None
    assert requests.claim(row['id']) is None
    runtime_module().continue_claim(publisher, claim, SECRET, lambda *_: True)
    status = requests.status('2', row['id'])
    assert status['state'] == 'applying' and status['publication'] == 'published'
    assert status['attempt_id'] and status['revision_id'] and status['result_digest']
    assert not status['terminal']
    assert requests.discover() == []
    assert requests.claim(row['id']) is None
    with publisher.engine.connect() as connection:
        revision = connection.scalar(select(publisher.tables['revision'].c.snapshot).where(
            publisher.tables['revision'].c.id == status['revision_id']))
        attempt = connection.scalar(select(publisher.tables['installation_attempt'].c.record).where(
            publisher.tables['installation_attempt'].c.id == status['attempt_id']))
    assert revision['publication']['approver_id'] == '2'
    assert revision['publication']['result_digest'] == status['result_digest']
    assert attempt['actor_id'] == '2' and attempt['reason'] == 'approval'


def test_request_lost_authority_parks_and_never_resumes(publisher):  # noqa: F811
    requests, row = submitted(publisher)
    ready(publisher, row)
    claim = requests.claim(row['id'])
    runtime_module().continue_claim(publisher, claim, SECRET, lambda *_: False)
    status = requests.status('2', row['id'])
    assert status['state'] == 'pending_approval' and status['terminal']
    assert status['failure'] == {'code': 'forbidden', 'error': 'forbidden', 'http_status': 403}
    assert status['attempt_id'] is None
    assert requests.discover() == []
    assert requests.claim(row['id']) is None


def test_request_corrupted_signature_fails_not_pending(publisher):  # noqa: F811
    requests, row = submitted(publisher)
    ready(publisher, row)
    claim = requests.claim(row['id'])
    runtime_module().continue_claim(publisher, claim, 'rotated-secret', lambda *_: True)
    assert requests.status('2', row['id'])['state'] == 'failed'
    assert requests.status('2', row['id'])['attempt_id'] is None
    context = verify_context(SECRET, row['authority_binding'])
    assert context['candidate_id'] == row['candidate_id'] and context['request_id'] == row['id']


def test_request_stale_fence_cannot_commit(publisher):  # noqa: F811
    requests, row = submitted(publisher)
    ready(publisher, row)
    claim = requests.claim(row['id'])
    with publisher.engine.begin() as connection:
        connection.execute(update(requests.table).where(requests.table.c.id == row['id']).values(
            fence=claim.fence + 1))
    runtime_module().continue_claim(publisher, claim, SECRET, lambda *_: True)
    assert requests.status('2', row['id'])['attempt_id'] is None


def test_request_lost_builder_is_not_reclaimed(publisher):  # noqa: F811
    requests, row = submitted(publisher)
    claim = publisher.claim(row['candidate_id'], lease_seconds=1)
    from sqlalchemy import text
    with publisher.engine.begin() as connection:
        connection.execute(update(publisher.tables['candidate']).where(
            publisher.tables['candidate'].c.id == row['candidate_id']).values(
                claim_until=text("clock_timestamp() - interval '1 second'")))
    assert publisher.claim_next() is None
    publisher.worker_exited(claim.worker_id)
    requests.discover()
    assert requests.status('2', row['id'])['state'] == 'failed'


def test_request_terminal_binding_immutable_and_restore_fenced(publisher):  # noqa: F811
    requests, row = submitted(publisher)
    from docassemble.base.managed_requests import fence_restored_requests
    with publisher.engine.begin() as connection:
        publisher._environment(connection)
        fence_restored_requests(connection, publisher.tables, publisher._now(connection))
    assert requests.status('2', row['id'])['state'] == 'failed'
    with pytest.raises(DBAPIError, match='request binding is immutable'):
        with publisher.engine.begin() as connection:
            connection.execute(update(requests.table).where(requests.table.c.id == row['id']).values(
                candidate_id=str(uuid.uuid4())))
    with pytest.raises(DBAPIError, match='request history is retained'):
        with publisher.engine.begin() as connection:
            connection.execute(requests.table.delete().where(requests.table.c.id == row['id']))
    with pytest.raises(DBAPIError, match='terminal request is immutable'):
        with publisher.engine.begin() as connection:
            connection.execute(update(requests.table).where(requests.table.c.id == row['id']).values(state='applying'))


def test_request_lost_publication_response_reconciles_exact_attempt(publisher, monkeypatch):  # noqa: F811
    requests, row = submitted(publisher)
    ready(publisher, row)
    claim = requests.claim(row['id'])
    original = publisher.approve
    def lost(*args, **kwargs):
        original(*args, **kwargs)
        raise ConnectionError('response lost after commit')
    monkeypatch.setattr(publisher, 'approve', lost)
    runtime_module().continue_claim(publisher, claim, SECRET, lambda *_: True)
    observed = requests.status('2', row['id'])
    assert observed['state'] == 'applying' and observed['attempt_id']
    assert requests.discover() == []
    assert requests.claim(row['id']) is None
    # The next finite runtime invocation observes committed SQL, so it cannot
    # even call approve a second time after the lost acknowledgement.
    monkeypatch.setattr(publisher, 'approve', lambda *_: pytest.fail('lost acknowledgement replay published twice'))
    assert requests.claim(row['id']) is None
    assert requests.status('2', row['id'])['attempt_id'] == observed['attempt_id']
    with publisher.engine.connect() as connection:
        assert len(list(connection.scalars(select(publisher.tables['installation_attempt'].c.id)))) == 1


def test_request_exact_terminal_identity_and_historical_success(publisher):  # noqa: F811
    requests, row = submitted(publisher)
    ready(publisher, row)
    runtime_module().continue_claim(publisher, requests.claim(row['id']), SECRET, lambda *_: True)
    status = requests.status('2', row['id'])
    attempts = publisher.tables['installation_attempt']
    with publisher.engine.begin() as connection:
        record = connection.scalar(select(attempts.c.record).where(attempts.c.id == status['attempt_id']))
        record.update(phase='succeeded', terminal={'outcome': 'applied-normal', 'normal_verified': True,
            'child_safe': True, 'identity': {'attempt_id': 'wrong', 'revision_id': status['revision_id']}})
        connection.execute(update(attempts).where(attempts.c.id == status['attempt_id']).values(record=record))
    with pytest.raises(PreparationError, match='request terminal binding invalid'):
        requests.discover()
    with publisher.engine.begin() as connection:
        record['terminal']['identity']['attempt_id'] = status['attempt_id']
        connection.execute(update(attempts).where(attempts.c.id == status['attempt_id']).values(record=record))
    requests.discover()
    applied = requests.status('2', row['id'])
    assert applied['state'] == 'applied' and applied['terminal_outcome'] == 'applied-normal'
    with publisher.engine.begin() as connection:
        environment = publisher._environment(connection)
        snapshot = dict(environment['snapshot'], runtime={'kind': 'unknown'})
        connection.execute(update(publisher.tables['environment_state']).values(snapshot=snapshot))
    assert requests.status('2', row['id'])['state'] == 'applied'
    assert requests.discover() == []


def test_original_migration_downgrade_fails_closed_without_dropping_request_history(publisher):  # noqa: F811
    from sqlalchemy import inspect, text
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    requests, row = submitted(publisher)
    path = Path(__file__).resolve().parents[3] / 'docassemble_webapp/docassemble/webapp/alembic/versions/05a100000001_managed_preparation.py'
    spec = importlib.util.spec_from_file_location('downgrade_original', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    def counts():
        with publisher.engine.connect() as connection:
            return {name: connection.scalar(text('SELECT count(*) FROM "' + name + '"'))
                    for name in inspect(connection).get_table_names(schema='preparation_test')}
    before = counts()
    with pytest.raises(DBAPIError, match='cannot drop table .* because other objects depend on it') as error:
        with publisher.engine.begin() as connection:
            with Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()
    assert error.value.orig.pgcode == '2BP01'  # DependentObjectsStillExist
    assert counts() == before
    assert requests.status('2', row['id'])['state'] == 'queued'


def test_request_recovery_after_rolled_back_continuation_uses_same_key(publisher):  # noqa: F811
    from sqlalchemy import text
    requests, row = submitted(publisher)
    ready(publisher, row)
    old_claim = requests.claim(row['id'])
    with publisher.engine.begin() as connection:
        connection.execute(update(requests.table).where(requests.table.c.id == row['id']).values(
            claim_until=text("clock_timestamp() - interval '1 second'")))
    # Prior guardian has exited, and no publication transaction committed.
    recovered = requests.claim(row['id'])
    assert recovered.fence == old_claim.fence + 1
    runtime_module().continue_claim(publisher, old_claim, SECRET, lambda *_: True)
    assert requests.status('2', row['id'])['attempt_id'] is None
    runtime_module().continue_claim(publisher, recovered, SECRET, lambda *_: True)
    observed = requests.status('2', row['id'])
    assert observed['state'] == 'applying' and observed['request_id'] == row['id']
    assert requests.claim(row['id']) is None


def test_request_owned_material_refusal_is_failed_not_pending(publisher):  # noqa: F811
    requests, row = submitted(publisher)
    ready(publisher, row)
    claim = requests.claim(row['id'])
    # Fresh general account/config authority remains; current material ownership
    # refuses. It must not become a discretionary authority-loss approval.
    original = publisher.authorize
    publisher.authorize = lambda connection, actor, operation, candidate: (
        candidate['operation'] == 'config' or operation == 'status') and original(connection, actor, operation, candidate)
    runtime_module().continue_claim(publisher, claim, SECRET, lambda *_: True)
    assert requests.status('2', row['id'])['state'] == 'failed'
    assert requests.status('2', row['id'])['attempt_id'] is None


@pytest.mark.parametrize('source', ['registry', 'git', 'direct', 'zip'])
def test_request_supported_source_keeps_checkpoint_and_continuation(publisher, tmp_path, monkeypatch, source):  # noqa: F811
    from test_direct_url_postgres import direct_result, wheel_bytes
    from docassemble_executor.direct_sources import resolve_direct_sources
    from test_zip_install_postgres import distribution
    requests = ManagedRequests(publisher)
    declaration = {'registry': 'newpkg==1.0', 'git': 'Example @ git+https://example.org/repo.git@main',
        'direct': 'ZipExample @ https://example.org/zip_example-1.0-py3-none-any.whl', 'zip': None}[source]
    upload = distribution(tmp_path / 'archive.zip') if source == 'zip' else None
    options = {'secret': SECRET, 'origin': {'mode': 'browser'}, 'pre_change_checkpoint': True}
    if upload:
        options['upload'] = upload
        # Both ingress and continuation retain the existing operator store seam.
        monkeypatch.setenv('DA_MANAGED_ARTIFACT_ROOT', str(tmp_path))
    request_id = requests.submit('2', declaration, 'source-' + source, **options)
    row = requests.status('2', request_id)
    assert row['checkpoint']['requested'] is True
    claim = publisher.claim(row['candidate_id'])
    if source == 'direct':
        store = tmp_path / 'direct'
        store.mkdir(mode=0o700)
        sources, _ = resolve_direct_sources(claim.inputs, store, download=lambda _: wheel_bytes())
        for material in sources.values():
            publisher.register_material(claim, str(uuid.uuid4()), str(store / material['digest']))
        produced = direct_result(publisher, claim.inputs, sources)
    elif source == 'git':
        from docassemble.base.managed_preparation import digest
        sources = {'example': dict(claim.inputs['git_source'], resolved_sha='a' * 40, ref_kind='branch')}
        produced = result(claim)
        inventory = dict(claim.inputs['baseline']['desired_inventory'])
        inventory['example'] = {'version': '1.0', 'source_digest': digest(sources['example'])}
        produced['bundle']['inventory'] = inventory
        produced['git_sources'] = sources
        produced['desired_diff'] = produced['runtime_diff'] = {'example': {'before': None, 'after': inventory['example']}}
    else:
        produced = result(claim)
        if source == 'zip':
            artifact = claim.inputs['artifact']
            produced['bundle']['inventory'] = dict(claim.inputs['baseline']['desired_inventory'])
            produced['bundle']['inventory'][claim.inputs['requirement']['normalized_name']] = {
                'version': artifact['version'], 'source_digest': artifact['digest']}
            produced['bundle']['artifacts'].append(artifact['digest'])
            inventory = produced['bundle']['inventory']
            produced['desired_diff'] = produced['runtime_diff'] = {name: {'before': claim.inputs['baseline']['desired_inventory'].get(name), 'after': pin}
                for name, pin in inventory.items() if claim.inputs['baseline']['desired_inventory'].get(name) != pin}
    assert publisher.publish_ready(claim, produced)
    runtime_module().continue_claim(publisher, requests.claim(request_id), SECRET, lambda *_: True)
    published = requests.status('2', request_id)
    assert published['state'] == 'applying' and published['checkpoint']['requested'] is True
    assert published['attempt_id'] and published['result_digest']


def test_additive_request_migration_preserves_pre_ticket_rows(publisher):  # noqa: F811
    """Real 05b5 shape -> 027 upgrade with retained candidate/publication/attempt."""
    from sqlalchemy import inspect, text
    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    candidate = publisher.prepare('2', 'newpkg==1.0', 'pre-ticket')
    claim = publisher.claim(candidate)
    assert publisher.publish_ready(claim, result(claim))
    publication = publisher.approve('2', candidate, publisher.status('2', candidate)['result_digest'], 'pre-ticket-approve')
    with publisher.engine.begin() as connection:
        assert connection.scalar(text('SELECT current_schema()')) == 'preparation_test'
        assert publisher.engine.url.render_as_string(hide_password=False) == __import__('os').environ['DA_PREPARATION_TEST_URL']
        connection.execute(text('DROP TABLE test_managed_change_request'))
        connection.execute(text('DROP FUNCTION test_managed_request_immutable()'))
        def rows():
            return {name: list(connection.execute(text('SELECT row_to_json(t) FROM "' + name + '" t ORDER BY row_to_json(t)::text')).scalars())
                    for name in inspect(connection).get_table_names(schema='preparation_test')}
        before = rows()
        path = Path(__file__).resolve().parents[3] / 'docassemble_webapp/docassemble/webapp/alembic/versions/027000000001_managed_change_requests.py'
        spec = importlib.util.spec_from_file_location('additive_request_upgrade', path)
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with Operations.context(MigrationContext.configure(connection)):
            migration.upgrade()
        after = rows()
        assert after.pop('test_managed_change_request') == []
        assert before == after
    assert publisher.publication_status('2', attempt_id=publication['attempt_id'])['revision_id'] == publication['revision_id']


def test_fresh_and_upgrade_request_schema_have_same_guards(protocol):  # noqa: F811
    from sqlalchemy import text
    with protocol.engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM pg_trigger WHERE tgrelid='test_managed_change_request'::regclass AND NOT tgisinternal")) == 1
        assert connection.scalar(text("SELECT count(*) FROM pg_indexes WHERE schemaname=current_schema() AND tablename='test_managed_change_request' AND indexname='test_managed_request_candidate'")) == 1
        assert connection.scalar(text("SELECT condeferrable AND condeferred FROM pg_constraint WHERE conrelid='test_managed_change_request'::regclass AND contype='f' AND confrelid='test_managed_candidate'::regclass")) is True


def timeout_receipt(requests, row, tmp_path, *, exit_code=81):
    from docassemble_executor.request_continuation import write_timeout_receipt
    captured = requests.launch_binding(row['id'])
    singleton = tmp_path / 'singleton'
    singleton.touch()
    assert write_timeout_receipt(tmp_path, singleton, captured, exit_code)
    return tmp_path / 'request-timeouts' / (row['id'] + '.json')


@pytest.mark.skipif(os.geteuid() not in trusted_receipt_uids(), reason='trusted receipt writer requires root or da-environment')
@pytest.mark.parametrize('scenario', ['queued', 'expired', 'unknown', 'stale', 'wrong-digest', 'published', 'applied'])
def test_timeout_receipt_discovery_respects_sql_binding_and_publication(publisher, tmp_path, scenario):  # noqa: F811
    from docassemble_executor.request_continuation import consume_timeout_receipts
    import json
    requests, row = submitted(publisher)
    ready(publisher, row)
    path = timeout_receipt(requests, row, tmp_path)
    if scenario == 'expired':
        receipt = json.loads(path.read_text())
        receipt['timestamp'] -= 86401
        path.write_text(json.dumps(receipt))
    elif scenario == 'unknown':
        receipt = json.loads(path.read_text())
        receipt['request_id'] = str(uuid.uuid4())
        new_path = path.with_name(receipt['request_id'] + '.json')
        path.rename(new_path)
        path = new_path
        path.write_text(json.dumps(receipt))
    elif scenario == 'wrong-digest':
        receipt = json.loads(path.read_text())
        receipt['result_digest'] = 'f' * 64
        path.write_text(json.dumps(receipt))
    elif scenario == 'stale':
        with publisher.engine.begin() as c:
            c.execute(update(requests.table).where(requests.table.c.id == row['id']).values(fence=9))
    elif scenario in ('published', 'applied'):
        runtime_module().continue_claim(publisher, requests.claim(row['id']), SECRET, lambda *_: True)
        if scenario == 'applied':
            with publisher.engine.begin() as c:
                current = requests._row(c, row['id'])
                requests._write(c, current, state='applied', outcome='applied-normal')
    before = requests.status('2', row['id'])
    assert consume_timeout_receipts(requests, tmp_path) == set()
    assert not path.exists()
    after = requests.status('2', row['id'])
    if scenario in ('queued', 'expired'):
        assert after['state'] == 'failed' and after['failure']['error'] == 'lock_timeout'
        assert requests.discover() == []
    else:
        assert after['state'] == before['state'] and after['attempt_id'] == before['attempt_id']


@pytest.mark.skipif(os.geteuid() == 0, reason='host root guardian drops to www-data outside private test environment; run as ubuntu')
def test_environment_lock_timeout_releases_real_admission_and_reconciles(publisher, tmp_path):  # noqa: F811
    """Hold EnvironmentState >10s. Actual admitted child exits 81, never applies."""
    import os
    import subprocess
    import sys
    import time
    from docassemble_executor.admission import Admission
    import json
    requests, row = submitted(publisher)
    ready(publisher, row)
    captured = requests.launch_binding(row['id'])
    state = tmp_path / 'authority'
    receipt_state = tmp_path / 'receipt-authority'
    receipt_state.mkdir(mode=0o700)
    # Test-only privileged bridge: retain ubuntu guardian, never mock receipt trust.
    subprocess.run(['sudo', '-n', 'chown', 'root:root', str(receipt_state)], check=True)
    helper = Path(__file__).with_name('privileged_receipts.py')
    repo = Path(__file__).resolve().parents[3]
    def privileged_receipt(command, **payload):
        started_at = time.time()
        output = subprocess.check_output(['sudo', '-n', 'env', 'PYTHONDONTWRITEBYTECODE=1',
            'PYTHONPATH=' + os.environ['PYTHONPATH'], sys.executable, str(helper), command, str(receipt_state),
            publisher.engine.url.render_as_string(hide_password=False), json.dumps(payload)], cwd='/tmp', text=True)
        created = [str(path) for path in repo.rglob('*') if path.is_file() and
                   path.stat().st_uid == 0 and path.stat().st_mtime >= started_at]
        assert not created, 'root receipt helper created repository artifacts: ' + repr(created)
        return json.loads(output.splitlines()[-1])
    Admission(state).open(consumers=True)
    singleton = state / 'managed-request-continuation.lock'
    singleton.touch()
    runtime_path = Path(__file__).resolve().parents[3] / 'docassemble_webapp/docassemble/webapp/packages/managed_requests.py'
    code = f'''import importlib.util
import os,sys
from docassemble.base.managed_publication import Publication
from docassemble.base.managed_requests import ManagedRequests
spec=importlib.util.spec_from_file_location('timeout_runtime',{str(runtime_path)!r})
runtime=importlib.util.module_from_spec(spec);spec.loader.exec_module(runtime)
engine=runtime.continuation_engine({publisher.engine.url.render_as_string(hide_password=False)!r}, {{'options':'-csearch_path=preparation_test'}})
service=Publication(engine,lambda *_:False,lambda *_:None,prefix='test_')
try:
    ManagedRequests(service).claim({row['id']!r})
except Exception as error:
    sys.exit(runtime.timeout_exit(error) or 1)
sys.exit(0)
'''
    with publisher.engine.begin() as lock:
        publisher._environment(lock)
        started = time.monotonic()
        child = subprocess.Popen([sys.executable, '-m', 'docassemble_executor.cli', 'run-consumer', '--', sys.executable, '-c', code],
            env=dict(os.environ, DA_UV_MANAGED='true', DA_MANAGED_STATE_DIR=str(state)), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stdout, stderr = child.communicate(timeout=18)
        assert child.returncode == 81, stdout + stderr
        assert 9 <= time.monotonic() - started < 18
        assert Admission(state).drain(1), 'timeout retained admission lease'
        written = privileged_receipt('write', captured=captured, exit_code=child.returncode, singleton=str(singleton))
        assert written['result'] is True and written['files'] == [row['id'] + '.json']
        consumed = privileged_receipt('consume')
        assert consumed['result'] == [row['id']] and consumed['files'] == [row['id'] + '.json']
    assert requests.status('2', row['id'])['attempt_id'] is None
    consumed = privileged_receipt('consume')
    assert consumed == {'result': [], 'files': []}
    assert requests.status('2', row['id'])['state'] == 'failed'
    assert requests.discover() == []


def test_three_claim_cap_is_atomic_durable_and_terminal(publisher):  # noqa: F811
    from sqlalchemy import text
    from concurrent.futures import ThreadPoolExecutor
    from docassemble.base.managed_requests import MAX_CONTINUATION_CLAIMS
    requests, row = submitted(publisher)
    ready(publisher, row)
    old = requests.claim(row['id'])
    for _ in range(MAX_CONTINUATION_CLAIMS - 1):
        with publisher.engine.begin() as c:
            c.execute(update(requests.table).where(requests.table.c.id == row['id']).values(
                claim_until=text("clock_timestamp() - interval '1 second'")))
        # Different discovery object stands in for a restarted launcher.
        requests = ManagedRequests(publisher)
        with ThreadPoolExecutor(2) as pool:
            contenders = list(pool.map(lambda _: requests.claim(row['id']), range(2)))
        assert sum(claim is not None for claim in contenders) == 1
    with publisher.engine.begin() as c:
        c.execute(update(requests.table).where(requests.table.c.id == row['id']).values(
            claim_until=text("clock_timestamp() - interval '1 second'")))
    assert ManagedRequests(publisher).claim(row['id']) is None
    status = requests.status('2', row['id'])
    assert status['state'] == 'failed' and status['failure']['code'] == 'continuation_attempt_limit'
    runtime_module().continue_claim(publisher, old, SECRET, lambda *_: True)
    assert requests.status('2', row['id'])['attempt_id'] is None
    assert requests.discover() == []


def test_launcher_death_after_timeout_before_receipt_is_bounded_and_fenced(publisher):  # noqa: F811
    from sqlalchemy import text
    requests, row = submitted(publisher)
    ready(publisher, row)
    old = requests.claim(row['id'])
    # Runtime exits after a rolled-back timeout; launcher dies without receipt.
    # Existing guardian now proves exit. A replacement gets only same key/plan.
    with publisher.engine.begin() as c:
        c.execute(update(requests.table).where(requests.table.c.id == row['id']).values(
            claim_until=text("clock_timestamp() - interval '1 second'")))
    recovered = ManagedRequests(publisher).claim(row['id'])
    runtime_module().continue_claim(publisher, old, SECRET, lambda *_: True)
    assert requests.status('2', row['id'])['attempt_id'] is None
    runtime_module().continue_claim(publisher, recovered, SECRET, lambda *_: True)
    published = requests.status('2', row['id'])
    assert published['state'] == 'applying' and published['attempt_id']
    for _ in range(2):
        assert requests.claim(row['id']) is None  # publication wins, no cap failure
    with publisher.engine.connect() as c:
        assert len(list(c.scalars(select(publisher.tables['installation_attempt'].c.id)))) == 1


def test_tracked_private_git_credential_conflict_and_secret_free_envelope(publisher, tmp_path, monkeypatch):  # noqa: F811
    from test_git_install_postgres import CREDENTIAL_DECLARATION, ROTATED_DECLARATION
    import json
    root = tmp_path / 'secrets'
    root.mkdir(mode=0o700)
    monkeypatch.setenv('DA_MANAGED_SECRET_ROOT', str(root))
    requests = ManagedRequests(publisher)
    request_id = requests.submit('2', CREDENTIAL_DECLARATION, 'private', secret=SECRET, origin={'mode': 'browser'})
    assert requests.submit('2', CREDENTIAL_DECLARATION, 'private', secret=SECRET, origin={'mode': 'browser'}) == request_id
    with pytest.raises(PreparationError, match='credential differs|credential.*conflict|idempotency key body mismatch'):
        requests.submit('2', ROTATED_DECLARATION, 'private', secret=SECRET, origin={'mode': 'browser'})
    assert 'DISPOSABLE' not in json.dumps(adapter.json_response_payload(requests.status('2', request_id)))
    assert requests.status('2', request_id)['attempt_id'] is None


def test_continue_claim_bound_authorize_rejects_other_genuine_actor_candidate(publisher, monkeypatch):  # noqa: F811
    """Grant admin to neutralise config policy; only bound actor scope may refuse."""
    from sqlalchemy import text
    with publisher.engine.begin() as c:
        c.execute(text("INSERT INTO test_user_roles VALUES (1,2)"))
    requests, first = submitted(publisher)
    other_id = requests.submit('1', 'otherpkg==1.0', 'other-actor', secret=SECRET,
                               origin={'mode': 'browser'})
    with publisher.engine.connect() as c:
        other = requests._row(c, other_id)
    for row in (first, other):
        ready(publisher, row)
    runtime = runtime_module()
    claim = requests.claim(first['id'])
    original_authorize, original_approve = publisher.authorize, publisher.approve
    delegated = []
    permission_calls = []
    def observe_permission(*args):
        permission_calls.append(args)
        return runtime.live_api_permission(*args)
    def observe_then_approve(*args, **kwargs):
        with publisher.engine.begin() as c:
            row = requests._row(c, claim.request_id)
            context = verify_context(SECRET, row['authority_binding'])
            candidate = publisher._candidate(c, other['candidate_id'])
            assert runtime.live_api_permission(context['origin'], '1', 'manage_packages')
            assert original_authorize(c, '1', 'approve', candidate)
            assert original_authorize(c, '1', 'approve', dict(candidate, operation='config'))
            permission_calls.clear()
            assert publisher.authorize(c, '1', 'approve', publisher._candidate(c, first['candidate_id'])) is False
            assert permission_calls == [], 'wrong actor reached credential reader instead of bound scope refusal'
            assert publisher.authorize(c, '1', 'approve', candidate) is False
            with pytest.raises(PreparationError, match='^forbidden$'):
                publisher._authorize(c, '1', 'approve', candidate)
        published = original_approve(*args, **kwargs)
        delegated.append(published)
        return published
    monkeypatch.setattr(publisher, 'approve', observe_then_approve)
    runtime.continue_claim(publisher, claim, SECRET, observe_permission)
    assert len(delegated) == 1, 'instrumentation must delegate to real approve'
    assert requests.status('2', first['id'])['attempt_id'] == delegated[0]['attempt_id']
    assert requests.status('1', other_id)['attempt_id'] is None


@pytest.mark.skipif(os.geteuid() not in trusted_receipt_uids(), reason='temp replacement SQL proof requires trusted writer')
def test_write_timeout_receipt_rejects_substituted_reason_before_sql_consumption(publisher, tmp_path, monkeypatch):  # noqa: F811
    """Reproduce the review's real temp unlink/replacement, on both schema paths."""
    import json
    from docassemble_executor import request_continuation as runtime
    requests, row = submitted(publisher)
    ready(publisher, row)
    captured = requests.launch_binding(row['id'])
    singleton = tmp_path / 'singleton'
    singleton.touch()
    before = requests.status('2', row['id'])
    original_dump = json.dump
    replaced = []
    def substitute_reason(record, stream, **kwargs):
        original_dump(record, stream, **kwargs)
        temporary = next((tmp_path / 'request-timeouts').iterdir())
        temporary.unlink()
        temporary.write_text(json.dumps(dict(record, exit_code=82, reason='statement_timeout')))
        temporary.chmod(0o600)
        replaced.append(True)
    with monkeypatch.context() as patch:
        patch.setattr(json, 'dump', substitute_reason)
        with pytest.raises(PreparationError, match='^request timeout receipt identity invalid$'):
            runtime.write_timeout_receipt(tmp_path, singleton, captured, 81)
    assert replaced == [True], 'must replace actual temp after delegating real write'
    assert not list((tmp_path / 'request-timeouts').iterdir())
    assert runtime.consume_timeout_receipts(requests, tmp_path) == set()
    assert requests.status('2', row['id']) == before
    # A subsequent exact original receipt is still valid; never substituted reason.
    assert runtime.write_timeout_receipt(tmp_path, singleton, captured, 81)
    assert runtime.consume_timeout_receipts(requests, tmp_path) == set()
    after = requests.status('2', row['id'])
    assert after['state'] == 'failed' and after['failure']['error'] == 'lock_timeout'
    assert after['attempt_id'] is None
