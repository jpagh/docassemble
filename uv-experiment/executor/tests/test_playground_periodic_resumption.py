"""Real boot/event-2 producer followed by fresh periodic live cuts; no rebasing."""
from copy import deepcopy
from datetime import UTC, datetime
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select, create_engine
from docassemble.base.managed_preparation import PreparationError
REAL_CREATE_ENGINE = create_engine

from docassemble_executor import durable_work, installation, roles
from docassemble_executor.admission import Admission
from docassemble_executor.authority import MutationLock, mutation_fd
from docassemble_executor.status import read_status_file
from playground_overlay_fixture import ROOT
from test_playground_control_authority import authority
from test_playground_control_readback import resumed_control
from test_playground_control_resumption import helper, checkpoint, armed
from test_resumption_capture import fixed_code, orchestrate
from resumption_terminal_api_fixture import API_KEY

# The reused boot-only fixture forbids polling. This module restores just that
# method to its real producer; all its mutation/selection tripwires remain active.
REAL_RUN_ONCE = installation.InstallationPoller.run_once
BOOT_BINDING_FIELDS = ('reconciliation', 'local_receipt_bound',
                       'local_applied_revision_id', 'local_attempt_id')


@pytest.fixture(autouse=True)
def external_periodic_paths(tmp_path, monkeypatch):
    # run_once.ensure_directories must not create the default deployment paths.
    for name, suffix in {'DA_ROOT': 'root', 'DA_MANAGED_STATE_DIR': 'state',
                         'DA_RUN_DIR': 'run', 'DA_LOG_DIR': 'log',
                         'DA_BUNDLE_DIR': 'bundles', 'DA_RUNTIME_VENV': 'runtime',
                         'UV_CACHE_DIR': 'cache'}.items():
        monkeypatch.setenv(name, str(tmp_path / suffix))


@pytest.fixture
def private_restart(fixed_code, monkeypatch):
    import playground_control_handoff as helper
    import playground_control_live as live
    worker = fixed_code
    control = worker.control
    sessions = orchestrate(worker, monkeypatch)
    assert len(sessions) == 1 and sessions[0].sealed
    monkeypatch.setattr(live, 'observe_parent_boot', lambda expected: __import__('test_playground_control_resumption').boot('200'))
    monkeypatch.setattr(live, 'process_identities', lambda paths: {check.name: deepcopy(check.processes) for check in control.checks})
    def authenticated_http(url, **kwargs):
        if url.startswith('/api/package_update_status'):
            response = worker.terminal_app.test_client().get(url, headers={'X-API-Key': kwargs.get('key', '')})
            return response.status_code, response.get_data(as_text=True)
        return control.http(url, **kwargs)
    with helper.ControlHandoff(worker.binding, 'control-restart', worker.base) as handoff:
        records = {worker.directory / name: raw for name, raw in worker.records.items() if name != 'lock'}
        with live.ControlLiveReader(handoff, ROOT / 'uv-experiment/preparation', control.paths) as reader:
            yield SimpleNamespace(control=control, handoff=handoff, records=records, reader=reader, http=authenticated_http,
                                  producer=worker)
        assert all(helper.private_read(path) == raw for path, raw in records.items())
        assert not (worker.directory / 'resumption-complete.json').exists()


def strict_readback(worker, http=None):
    control = worker.control
    return control.namespace['control_readback'](control.authority.engine, 'proof_', control.paths,
        control.authority.service, http or control.http, 'key', worker.handoff, worker.handoff.previous['proof'], restart=True)


@pytest.fixture
def periodic_control(private_restart, monkeypatch):
    control = private_restart.control
    strict_readback(private_restart)  # Legacy strict generation-2 compatibility cut.
    monkeypatch.setattr(installation.InstallationPoller, 'run_once', REAL_RUN_ONCE)
    monkeypatch.setattr(installation.Installation, '_now', lambda *_: datetime(2026, 10, 24, tzinfo=UTC))
    installer = installation.Installation(control.authority.engine, lambda *_: False, 'proof_')
    poller = installation.InstallationPoller(installer, control.paths,
        Path(os.environ['DA_DURABLE_WORK_STORE']), Path(os.environ['DA_QUALIFIED_IMAGE_BASELINE']))
    processes = read_status_file(control.paths.status_file)['role_processes']
    assert processes and all(processes.values())
    # Installed runtime and process incarnations are external boundaries, not
    # _reported_healthy, retained-manifest, SQL normal authority or polling gates.
    monkeypatch.setattr(roles, 'process_identities', lambda *_: deepcopy(processes))
    monkeypatch.setattr(installation, 'verify_environment', lambda *_: SimpleNamespace(ok=True))

    def forbidden(*args, **kwargs):
        pytest.fail('healthy periodic turn dispatched report replay, normal handoff or a consumer')

    monkeypatch.setattr(installation.InstallationPoller, '_report_normal', forbidden)
    monkeypatch.setattr(installation.Installation, 'report_terminal', forbidden)
    monkeypatch.setattr('docassemble_executor.consumers.run_consumer', forbidden)
    writes = []
    host_update = ('UPDATE ' + control.authority.tables['host_environment'].name + ' SET ').upper()

    def only_host_update(connection, cursor, statement, parameters, context, executemany):
        sql = statement.lstrip().upper()
        if sql.startswith('SELECT') or context.execution_options.get('proof_falsification'):
            return
        assert sql.startswith(host_update), 'periodic turn wrote installation/selection SQL'
        writes.append(statement)  # No parameter/config/authorization logging.

    event.listen(control.authority.engine, 'before_cursor_execute', only_host_update)
    try:
        yield SimpleNamespace(control=control, handoff=private_restart.handoff,
                              installer=installer, poller=poller, writes=writes,
                              reader=private_restart.reader, http=private_restart.http, producer=private_restart.producer, sql_guard=only_host_update)
    finally:
        event.remove(control.authority.engine, 'before_cursor_execute', only_host_update)


def graph(control):
    return control.authority.helper.read_control_graph(control.authority.engine, 'proof_', control.authority.service, control.authority.applied['request_id'])


def cut(control):
    current = graph(control)
    with control.authority.engine.connect() as connection:
        host = dict(connection.execute(select(control.authority.tables['host_environment'])).mappings().one())
    raw = control.authority.helper.AUDIT.read_bytes()
    local = read_status_file(control.paths.status_file)
    code, payload = control.http('/status.json')
    assert code == 200
    public = json.loads(payload)
    helper = control.authority.helper
    # Validation, not acceptance against a rebased predecessor. The unchanged
    # strict assert_control_graph/readback below still rejects generation 3.
    observed = helper.validate_control_graph(current, control.paths, control.proof['authority']['applied'],
        expected_audit=control.proof['authority']['managed_audit_sha256'], restart=True)
    presence = lambda projection: {field: field in projection for field in BOOT_BINDING_FIELDS}
    summary = {'proof_sha256': helper.sha(helper.canonical(control.proof)),
        'claim': observed['claim'], 'hosts': current['hosts'],
        'environment': observed['environment'], 'attempt_ids': observed['attempt_ids'],
        'authority_sha256': helper.sha(helper.canonical(observed)),
        'audit': {'bytes': len(raw), 'sha256': helper.sha(raw),
                  'prefix_sha256': helper.sha(raw[:-12]), 'suffix_hex': raw[-12:].hex()},
        'sql_binding_fields': presence(host['observation']),
        'local_top_binding_fields': presence(local), 'local_nested_binding_fields': presence(local['publication']),
        'http_top_binding_fields': presence(public), 'http_nested_binding_fields': presence(public['publication']),
        'host_generation': host['generation'], 'host_id': host['id']}
    return SimpleNamespace(graph=current, host=host, local=local, public=public, observed=observed, summary=summary)


def private_bytes(control):
    return {str(path): path.read_bytes() for path in
        (control.paths.journal_file, control.paths.applied_file, control.authority.helper.AUDIT,
         control.paths.state_dir / 'publication-reported.json', control.paths.state_dir / 'installation-host.json')}


def healthy_turn(worker, *, hold_reacquired_lock=False):
    assert worker.poller.run_once(retain_live_health=True) == 'healthy'
    with pytest.raises(RuntimeError, match='exclusive mutation authority'):
        mutation_fd()  # The actual run_once finally released authority.

    def publish():
        # Exactly the non-busy installation turn's order in run_durable_work.
        # No pending requests means real discovery launches no consumer.
        durable_work.continue_requests(worker.installer, worker.control.paths)
        durable_work.publish_live_status(worker.installer, worker.control.paths)

    if hold_reacquired_lock:
        with MutationLock(worker.control.paths.state_dir):
            with pytest.raises(installation.InstallationBusy):
                worker.poller.run_once(retain_live_health=True)
            publish()  # Real publisher is outside run_once's MutationLock.
    else:
        publish()


def assert_publication_without_replay(worker, before, after, files, proof_bytes):
    control = worker.control
    expected = control.proof['authority']
    assert before.host['id'] == after.host['id'] == expected['claim']['host_id']
    assert before.host['generation'] == 2 and after.host['generation'] == 3
    assert before.graph['hosts'] == [{'id': expected['claim']['host_id'], 'generation': 2}]
    assert after.graph['hosts'] == [{'id': expected['claim']['host_id'], 'generation': 3}]
    assert {key: value for key, value in before.graph.items() if key != 'hosts'} == {
        key: value for key, value in after.graph.items() if key != 'hosts'}
    assert {key: value for key, value in before.observed.items() if key != 'hosts'} == {
        key: value for key, value in after.observed.items() if key != 'hosts'}
    assert before.observed['claim'] == after.observed['claim'] == expected['claim']
    assert before.observed['receipt'] == after.observed['receipt'] == expected['receipt']
    assert after.observed['attempt_ids'] == expected['attempt_ids'] == ['attempt']
    assert before.observed['environment']['runtime_generation'] == after.observed['environment']['runtime_generation'] == 5
    assert expected['environment']['runtime_generation'] == 3 and expected['claim']['runtime_generation'] == 2
    assert private_bytes(control) == files
    assert control.authority.helper.canonical(control.proof) == proof_bytes
    assert len(worker.writes) == 1
    assert Admission(control.paths.state_dir).state()['mode'] == 'open'
    assert after.local['normal_ready'] is after.public['normal_ready'] is True
    assert after.local['mode'] == after.public['mode'] == 'normal'
    assert after.host['observation'] == after.local['publication'] == after.public['publication']
    for field in BOOT_BINDING_FIELDS:
        assert field in before.host['observation'] and field in before.local['publication'] and field in before.public['publication']
        assert field not in after.host['observation'] and field not in after.local['publication'] and field not in after.public['publication']
        assert after.local[field] == before.local[field] == after.public[field] == before.public[field]
    assert after.local['reconciliation'] == 'resumed-normal' and after.local['local_receipt_bound'] is True
    assert control.calls == [[control.paths.uv_binary, '--version']]
    assert after.summary['audit'] == before.summary['audit']
    assert after.summary['audit']['prefix_sha256'] == expected['managed_audit_sha256']
    assert after.summary['audit']['suffix_hex'] == '30092d2d76657273696f6e0a'


def save_evidence(tmp_path, schedule, before, after, refusal):
    evidence = {'schedule': schedule, 'before': before.summary, 'after': after.summary, 'refusal': refusal}
    raw = json.dumps(evidence, sort_keys=True)
    assert 'SECRET' not in raw and '/private/path' not in raw
    (tmp_path / 'periodic-resumption-evidence.json').write_text(raw)
    print('PERIODIC_RESUMPTION ' + raw)


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('resumed_control', ['process-boundary', 'root-wrapper'], indirect=True)
@pytest.mark.parametrize('schedule', ['baseline-before-live', 'lock-reacquired-after-run-once'])
def test_periodic_publication_between_saved_baseline_and_live_readback_accepts_authenticated_event_without_replay(periodic_control, tmp_path, schedule):
    worker = periodic_control
    control = worker.control
    before = cut(control)
    files = private_bytes(control)
    proof_bytes = control.authority.helper.canonical(control.proof)
    baseline = tmp_path / 'saved-baseline.json'
    baseline.write_text(json.dumps(before.summary, sort_keys=True))
    healthy_turn(worker, hold_reacquired_lock=schedule == 'lock-reacquired-after-run-once')
    after = cut(control)
    assert json.loads(baseline.read_text()) == before.summary
    assert_publication_without_replay(worker, before, after, files, proof_bytes)
    with pytest.raises(AssertionError, match='control restart first host generation changed'):
        strict_readback(worker)
    applied, status = live_readback(worker)
    assert applied['attempt_id'] == control.proof['authority']['applied']['attempt_id']
    assert status['host_generation'] == 3
    live_readback(worker)
    worker.reader.continuity()
    assert worker.reader.event['authority']['hosts'][0]['generation'] == 2
    save_evidence(tmp_path, schedule, before, after, 'legacy strict refuses; authentic event + two fresh live cuts accepted')


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('resumed_control', ['process-boundary', 'root-wrapper'], indirect=True)
def test_periodic_publication_after_real_sql_validation_refuses_missing_nested_boot_binding(periodic_control, tmp_path):
    worker = periodic_control
    control = worker.control
    before = cut(control)
    files = private_bytes(control)
    proof_bytes = control.authority.helper.canonical(control.proof)
    requests = []

    def scheduled_http(url, **kwargs):
        requests.append(url)
        if url == '/status.json':
            # control_readback has finished its real strict authority SQL cut at
            # generation 2. Publish before its separate real HTTP status cut.
            assert requests == ['/api/package_update_status?request_id=' + control.authority.applied['request_id'], '/health_check?ready=1', '/status.json']
            healthy_turn(worker)
        return control.http(url, **kwargs)

    with pytest.raises(KeyError, match='reconciliation'):
        strict_readback(worker, scheduled_http)
    after = cut(control)
    assert_publication_without_replay(worker, before, after, files, proof_bytes)
    # A subsequent *live* SQL comparison refuses, too; no expected-host rebasing.
    with pytest.raises(AssertionError, match='control restart first host generation changed'):
        strict_readback(worker)
    save_evidence(tmp_path, 'sql-validation-before-http-publication', before, after, 'KeyError: reconciliation')


def live_readback(worker, http=None, *, outer_checks=None):
    control = worker.control
    return worker.reader.readback(control.authority.engine, 'proof_', control.authority.service,
                                  http or worker.http, API_KEY, outer_checks=outer_checks)


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('resumed_control', ['process-boundary', 'root-wrapper'], indirect=True)
def test_periodic_publication_after_sql_before_http_retries_real_mixed_cut(periodic_control):
    worker = periodic_control
    statuses = 0
    def http(url, **kwargs):
        nonlocal statuses
        if url == '/status.json':
            statuses += 1
            if statuses == 2:  # Outer health cut finished; first short SQL P is 2.
                healthy_turn(worker)
        return worker.http(url, **kwargs)
    _, status = live_readback(worker, http)
    assert status['host_generation'] == 3 and statuses >= 3
    assert worker.reader.previous_hosts == {worker.control.proof['authority']['claim']['host_id']: 3}
    live_readback(worker)
    worker.reader.continuity()


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('resumed_control', ['process-boundary', 'root-wrapper'], indirect=True)
@pytest.mark.parametrize('corrupt_readback', [None, 1, 2])
def test_periodic_publication_during_slow_material_and_isolation_both_outer_spans(periodic_control, monkeypatch, tmp_path, corrupt_readback):
    import threading
    import playground_control_live as live
    from docassemble_executor import registry_builder
    worker = periodic_control
    control = worker.control
    files, proof_bytes, before = private_bytes(control), control.authority.helper.canonical(control.proof), graph(control)
    directory = Path(os.environ['DA_DURABLE_WORK_STORE']) / control.proof['authority']['published_bundle']['digest']
    material = directory / 'installed-material.json'
    expected = json.loads((directory / 'manifest.json').read_text())[material.name]
    original_material, original_hash, original_open = live.verify_live_material, registry_builder.sha256_file, Path.open
    reader_thread = threading.current_thread()
    state = SimpleNamespace(readback=0, scan=0, verifying=False, hashing=False)
    order, digests, failures = [], [], []
    mark = lambda name: order.append((state.readback, name))

    # Real concurrent periodic SQL needs separate connections to the same DB.
    engine = REAL_CREATE_ENGINE('sqlite:///' + str(tmp_path / 'slow-hash.sqlite'), connect_args={'check_same_thread': False})
    original_engine = control.authority.engine
    source, target = original_engine.raw_connection(), engine.raw_connection()
    source.driver_connection.backup(target.driver_connection)
    source.close(); target.close()
    event.listen(engine, 'before_cursor_execute', worker.sql_guard)
    control.authority.engine = control.authority.service.engine = worker.installer.engine = engine
    paused, release = threading.Event(), threading.Event()

    class HashRead:
        """Short real reads; pause after SHA256 consumed byte 1, before byte 2."""
        def __init__(self, handle):
            self.handle, self.reads = handle, 0
        def __enter__(self):
            self.handle.__enter__()
            return self
        def __exit__(self, *args):
            return self.handle.__exit__(*args)
        def read(self, size):
            assert size == 1024 * 1024  # The actual bundles.sha256_file loop.
            self.reads += 1
            if self.reads == 2 and state.scan == 1:
                assert self.handle.tell() == 1 and state.hashing and state.verifying
                mark('hash-paused-after-prefix')
                paused.set()
                assert release.wait(10), 'periodic turns did not release actual hash read'
                if corrupt_readback == state.readback:
                    material.write_bytes(b'{!')  # Same length, manifest unchanged; corrupt unread byte 2.
                    mark('retained-material-corrupted')
                mark('hash-read-resumed')
            return self.handle.read(min(size, 1))  # No fabricated bytes/digest.

    def open_material(path, *args, **kwargs):
        if path == material and args == ('rb',) and threading.current_thread() is reader_thread and state.hashing:
            # Avoid Python read-ahead hiding the deliberate unread-byte corruption.
            return HashRead(original_open(path, *args, buffering=0, **kwargs))
        return original_open(path, *args, **kwargs)

    def hash_material(path):
        if path != material or threading.current_thread() is not reader_thread or not state.verifying:
            return original_hash(path)
        state.scan += 1
        state.hashing = True
        mark('hash-begin-' + str(state.scan))
        try:
            actual = original_hash(path)  # Real streaming SHA256, compared by verify_retained.
            digests.append((state.readback, actual))
            mark('hash-end-' + str(state.scan))
            return actual
        finally:
            state.hashing = False

    def publish():
        try:
            assert paused.wait(10), 'actual retained hash never paused'
            for turn in range(1, 4):
                assert state.verifying and state.hashing
                healthy_turn(worker)
                assert state.verifying and state.hashing
                mark('periodic-' + str(turn))
        except BaseException as error:
            failures.append(error)
        finally:
            release.set()

    def slow(paths, authority, **kwargs):
        state.scan, state.verifying = 0, True
        paused.clear(); release.clear()
        mark('material-begin')
        thread = threading.Thread(target=publish)
        thread.start()
        try:
            original_material(paths, authority, **kwargs)  # Installed-runtime verification remains doubled.
            mark('material-end')
        except PreparationError:
            mark('material-refused')
            raise
        finally:
            release.set()
            thread.join(10)
            state.verifying = False
            assert not thread.is_alive() and not failures

    def outer():
        assert not state.verifying and not state.hashing
        mark('isolation-surface')
        healthy_turn(worker)

    monkeypatch.setattr(Path, 'open', open_material)
    monkeypatch.setattr(registry_builder, 'sha256_file', hash_material)
    monkeypatch.setattr(live, 'verify_live_material', slow)
    try:
        for number in (1, 2):
            state.readback = number
            mark('readback-begin')
            if corrupt_readback == number:
                with pytest.raises(PreparationError, match='retained bytes mismatch'):
                    live_readback(worker, outer_checks=outer)
                mark('readback-refused')
            else:
                status = live_readback(worker, outer_checks=outer)[1]
                mark('readback-completed')
                assert status['host_generation'] == 2 + 4 * number
            names = [name for cut_number, name in order if cut_number == number]
            prefix = ['readback-begin', 'material-begin', 'hash-begin-1', 'hash-paused-after-prefix',
                      'periodic-1', 'periodic-2', 'periodic-3']
            if corrupt_readback == number:
                assert names == prefix + ['retained-material-corrupted', 'hash-read-resumed', 'hash-end-1',
                                          'material-refused', 'readback-refused']
                assert digests[-1][1] != expected
                assert worker.reader.previous_hosts == (None if number == 1 else {control.proof['authority']['claim']['host_id']: 6})
                break
            assert names == prefix + ['hash-read-resumed', 'hash-end-1', 'hash-begin-2', 'hash-end-2',
                                      'material-end', 'isolation-surface', 'readback-completed']
            assert [value for cut_number, value in digests if cut_number == number] == [expected, expected]
        if corrupt_readback is None:
            worker.reader.continuity()
        assert private_bytes(control) == files and control.authority.helper.canonical(control.proof) == proof_bytes
        after = graph(control)
        assert {k: v for k, v in before.items() if k != 'hosts'} == {k: v for k, v in after.items() if k != 'hosts'}
        assert len(worker.writes) == (8 if corrupt_readback is None else 4 * corrupt_readback - 1)
        assert control.calls == [[control.paths.uv_binary, '--version']]
        assert not (worker.producer.directory / 'resumption-complete.json').exists()
        print('SLOW_RETAINED_HASH ' + json.dumps({'corrupt_readback': corrupt_readback, 'order': order, 'digests': digests}))
    finally:
        control.authority.engine = control.authority.service.engine = worker.installer.engine = original_engine
        event.remove(engine, 'before_cursor_execute', worker.sql_guard)
        engine.dispose()


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_periodic_local_before_sql_commit_real_barrier_rejects_mixed_then_accepts(periodic_control, monkeypatch, tmp_path):
    """File SQLite writer commits only after a reader observes local N+1 / SQL N."""
    import threading
    from sqlalchemy import create_engine
    worker = periodic_control
    control = worker.control
    # Move the same real original graph to a file DB before scheduling concurrency.
    engine = REAL_CREATE_ENGINE('sqlite:///' + str(tmp_path / 'concurrent.sqlite'), connect_args={'check_same_thread': False})
    raw = control.authority.engine.raw_connection()
    target = engine.raw_connection()
    raw.driver_connection.backup(target.driver_connection)
    raw.close(); target.close()
    event.listen(engine, 'before_cursor_execute', worker.sql_guard)
    original_engine = control.authority.engine
    control.authority.engine = control.authority.service.engine = worker.installer.engine = engine
    local_written, release = threading.Event(), threading.Event()
    failures = []
    real_write = durable_work.write_status
    def barrier(paths, status):
        real_write(paths, status)
        local_written.set()
        assert release.wait(5), 'test SQL commit was never released'
    monkeypatch.setattr(durable_work, 'write_status', barrier)
    def publish():
        try:
            durable_work.publish_live_status(worker.installer, control.paths)
        except BaseException as error:
            failures.append(error)
    thread = threading.Thread(target=publish)
    statuses = 0
    mixed = []
    def http(url, **kwargs):
        nonlocal statuses
        if url == '/status.json':
            statuses += 1
            if statuses == 2:
                thread.start()
                assert local_written.wait(5)
                assert graph(control)['hosts'][0]['generation'] == 2
                assert read_status_file(control.paths.status_file)['host_generation'] == 3
                mixed.append(True)
            elif statuses == 3:  # First short attempt saw P=Q=2 / HTTP=3.
                release.set()
                thread.join(5)
                assert not thread.is_alive()
        return worker.http(url, **kwargs)
    try:
        _, status = live_readback(worker, http)
        assert mixed == [True] and not failures and status['host_generation'] == 3
        assert worker.reader.previous_hosts == {control.proof['authority']['claim']['host_id']: 3}
    finally:
        release.set()
        if thread.ident is not None:
            thread.join(5)
        control.authority.engine = control.authority.service.engine = original_engine
        engine.dispose()


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('target', ['event', 'boot', 'epoch', 'roles', 'audit', 'audit-owner', 'audit-mode', 'audit-link', 'journal', 'reported', 'ownership',
                                    'host', 'host-bool', 'host-regression', 'local', 'http', 'material'])
@pytest.mark.parametrize('read_number', [1, 2])
def test_live_readback_falsifications_at_both_fresh_cuts_fail_immediately(periodic_control, monkeypatch, target, read_number):
    import playground_control_live as live
    from sqlalchemy import update
    from docassemble_executor.state import _atomic_write_json
    from test_playground_control_authority import mutate
    from test_playground_control_resumption import boot
    worker = periodic_control
    control = worker.control
    if read_number == 2:
        live_readback(worker)
        healthy_turn(worker)
    http = worker.http
    if target == 'event':
        (worker.producer.directory / 'resumption-event.json').write_bytes(b'{}')
    elif target == 'boot':
        monkeypatch.setattr(live, 'observe_parent_boot', lambda expected: boot('300'))
    elif target == 'epoch':
        Admission(control.paths.state_dir).prepare(); Admission(control.paths.state_dir).open(consumers=True)
    elif target == 'roles':
        monkeypatch.setattr(live, 'process_identities', lambda paths: {})
    elif target == 'audit':
        with control.authority.helper.AUDIT.open('ab') as output: output.write(b'0\t--version\n')
    elif target == 'audit-owner':
        os.chown(control.authority.helper.AUDIT, 0, 0)
    elif target == 'audit-mode':
        control.authority.helper.AUDIT.chmod(0o664)
    elif target == 'audit-link':
        audit = control.authority.helper.AUDIT
        os.link(audit, audit.parent / 'alias')
    elif target in ('journal', 'reported'):
        path = control.paths.journal_file if target == 'journal' else control.paths.state_dir / 'publication-reported.json'
        path.write_bytes(b'{}')
    elif target == 'ownership':
        with control.authority.engine.begin() as connection:
            connection.execution_options(proof_falsification=True)
            connection.execute(update(control.authority.tables['package_identity']).values(owner_id='foreign'))
    elif target in ('host', 'host-bool', 'host-regression'):
        hosts = control.authority.tables['host_environment']
        with control.authority.engine.begin() as connection:
            if target == 'host':
                connection.execute(update(hosts).values(id='foreign'))
            elif target == 'host-regression':
                connection.execute(update(hosts).values(generation=1))
            else:
                row = connection.execute(select(hosts)).mappings().one()
                observation = dict(row['observation'], host_generation=True)
                connection.execute(update(hosts).values(observation=observation))
    elif target in ('local', 'http'):
        status = read_status_file(control.paths.status_file)
        status['publication']['attempt_id'] = 'foreign'
        if target == 'local':
            _atomic_write_json(control.paths.status_file, status)
        else:
            def http(url, **kwargs):
                return (200, json.dumps(status)) if url == '/status.json' else worker.http(url, **kwargs)
    elif target == 'material':
        (Path(os.environ['DA_DURABLE_WORK_STORE']) / control.proof['authority']['published_bundle']['digest'] / 'installed-material.json').write_text('{"tampered":true}')
    with pytest.raises((AssertionError, KeyError, ValueError, FileNotFoundError, PreparationError)):
        live_readback(worker, http)
    assert not (worker.producer.directory / 'resumption-complete.json').exists()


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_live_window_three_attempt_bound_and_unhealthy_not_retried(periodic_control, monkeypatch):
    worker = periodic_control
    statuses = 0
    def mixing(url, **kwargs):
        nonlocal statuses
        if url == '/status.json':
            statuses += 1
            if statuses in (2, 4, 6):
                healthy_turn(worker)
        return worker.http(url, **kwargs)
    with pytest.raises(AssertionError, match='exhausted live window'):
        live_readback(worker, mixing)
    assert statuses == 7 and worker.reader.previous_hosts is None
    statuses = 0
    def unhealthy(url, **kwargs):
        nonlocal statuses
        if url == '/status.json':
            statuses += 1
            return 503, '{}'
        return worker.http(url, **kwargs)
    with pytest.raises(AssertionError):
        live_readback(worker, unhealthy)
    assert statuses == 1


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_live_window_deadline_and_same_generation_projection_change_refuse(periodic_control, monkeypatch):
    import playground_control_live as live
    import time
    worker = periodic_control
    status_requests = 0
    def slow(url, **kwargs):
        nonlocal status_requests
        if url == '/status.json':
            status_requests += 1
            if status_requests == 2:
                assert 0 < kwargs['timeout'] <= .03
                time.sleep(.04)
        return worker.http(url, **kwargs)
    monkeypatch.setattr(live, 'WINDOW_NS', 30_000_000)
    with pytest.raises(AssertionError, match='deadline'):
        live_readback(worker, slow)
    assert worker.reader.previous_hosts is None
    monkeypatch.setattr(live, 'WINDOW_NS', 15_000_000_000)
    def changed(url, **kwargs):
        code, body = worker.http(url, **kwargs)
        if url == '/status.json':
            status = json.loads(body)
            status['publication']['observed_at'] = 'same-generation-forgery'
            return code, json.dumps(status)
        return code, body
    with pytest.raises(AssertionError, match='without progression'):
        live_readback(worker, changed)
    assert worker.reader.previous_hosts is None
