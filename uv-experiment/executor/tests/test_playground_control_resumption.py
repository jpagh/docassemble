"""Slice1 private arm and exact-event predicates using real terminal/boot records.

Boot/image identities are supplied fixture observations, not /proc/Docker attestations.
There is deliberately no autonomous producer or relaxed current proof readback.
"""
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
import json
import os
import pwd
import shutil
import signal
from types import SimpleNamespace

import pytest
from sqlalchemy import event as sql_event, update

from docassemble_executor import durable_work, installation
from docassemble_executor.state import _atomic_write_json
from playground_overlay_fixture import ROOT
from test_playground_control_authority import authority as authority  # pytest fixture export
from test_playground_control_readback import resumed_control as resumed_control  # pytest fixture export

PREPARATION = ROOT / 'uv-experiment/preparation'


@pytest.fixture
def helper(monkeypatch):
    monkeypatch.syspath_prepend(str(PREPARATION))
    import playground_control_resumption
    return playground_control_resumption


def boot(start='100'):
    return {'kernel_boot_id': '00000000-0000-0000-0000-000000000002',
            'pid_namespace': {'device': 4, 'inode': 123}, 'pid1_start_tick': start,
            'executable': '/usr/share/docassemble/uv-python/cpython-3.14.4/bin/python3.14',
            'topology': 'root-pid1-executor', 'pid': 1, 'euid': 0}


@pytest.fixture
def checkpoint(resumed_control, helper, tmp_path):
    import playground_control_handoff as handoff
    control = resumed_control
    _atomic_write_json(control.paths.state_dir / 'publication-reported.json', control.proof['authority']['claim'])
    (control.paths.state_dir / 'installation-host.json').chmod(0o600)
    binding = {'run_id': 'b' * 32, 'container_id': 'c' * 64,
               'source_sha256': handoff.source_sha256(PREPARATION),
               'zip_sha256': control.proof['authority']['original_zip_sha256']}
    base = tmp_path / 'private'
    witnesses = tmp_path / 'predecessor-witnesses'
    witnesses.mkdir(mode=0o700)
    workspace = control.site / '.staging' / ('f' * 32)
    row = {'pid': 42, 'uid': 33, 'executable': '/usr/local/libexec/uv-pinned', 'witness_uid': 0, 'exit': 0,
           'argv': ['/usr/local/libexec/uv-pinned', '--no-config', 'pip', 'install', '--no-deps', '--offline',
                    '--no-build', '--no-build-isolation', '--target', str(workspace / 'site'),
                    str(workspace / 'wheels/docassemble_qualified26-1-py3-none-any.whl')]}
    for stage in ('control', 'control-checkpoint'):
        raw = (json.dumps(row) + '\n').encode() if stage == 'control' else b''
        path = witnesses / (stage + '.jsonl')
        path.write_bytes(raw)
        path.chmod(0o600)
        with handoff.ControlHandoff(binding, stage, base) as chain:
            chain.complete(control.proof, {'exit': 0, 'sha256': handoff.sha(raw)})
    directory = base / binding['run_id']
    records = {p.name: p.read_bytes() for p in directory.iterdir()}
    return SimpleNamespace(control=control, helper=helper, binding=binding, base=base, directory=directory,
                           records=records, witnesses=witnesses)


@pytest.fixture
def armed(checkpoint):
    worker = checkpoint
    helper, control, binding, base, directory, records = (
        worker.helper, worker.control, worker.binding, worker.base, worker.directory, worker.records)
    inputs = helper.read_local_inputs(control.paths)
    audit = control.authority.helper.AUDIT.read_bytes()
    writes = []
    def select_only(connection, cursor, statement, *args):
        writes.append(statement)
        assert statement.lstrip().upper().startswith('SELECT'), 'arm mutated SQL'
    sql_event.listen(control.authority.engine, 'before_cursor_execute', select_only)
    try:
        with helper.ControlResumptionArm(binding, base) as chain:
            authorization = chain.arm(control.authority.engine, 'proof_', control.paths, control.authority.service,
                preparation=PREPARATION, preboot=boot(), image_id='d' * 64,
                producer_sources=helper.producer_source_manifest(PREPARATION))
    finally:
        sql_event.remove(control.authority.engine, 'before_cursor_execute', select_only)
    assert writes and helper.read_local_inputs(control.paths) == inputs
    assert control.authority.helper.AUDIT.read_bytes() == audit
    assert all((directory / name).read_bytes() == raw for name, raw in records.items())
    assert not (directory / 'restart.started').exists()
    assert not (directory / 'resumption-complete.json').exists()
    return SimpleNamespace(control=control, helper=helper, binding=binding, base=base, directory=directory,
                           authorization=authorization, inputs=inputs, records=records, witnesses=worker.witnesses)


def arm_checkpoint(worker):
    control, h = worker.control, worker.helper
    with h.ControlResumptionArm(worker.binding, worker.base) as chain:
        return chain.arm(control.authority.engine, 'proof_', control.paths, control.authority.service,
            preparation=PREPARATION, preboot=boot(), image_id='d' * 64,
            producer_sources=h.producer_source_manifest(PREPARATION))


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('mode', [0o600, 0o644])
def test_resumption_root_arm_reads_worker_audit_once_after_real_source_and_authority_preflight(checkpoint, monkeypatch, mode):
    import playground_control_audit as audit_helper
    w = checkpoint
    path = w.control.authority.helper.AUDIT
    account = pwd.getpwnam(os.environ['DA_ENVIRONMENT_USER'])
    path.chmod(mode)
    before = path.stat()
    assert (before.st_uid, before.st_gid) == (account.pw_uid, account.pw_gid) and before.st_uid != 0
    with pytest.raises(AssertionError, match='untrusted proof mode/owner'):
        w.helper.private_read(path, modes=(0o600, 0o644))
    read, capture = os.read, w.control.authority.helper.read_control_capture
    byte_reads, sql_cuts = [], []
    def audit_read(fd, size):
        raw = read(fd, size)
        if raw and os.readlink('/proc/self/fd/' + str(fd)) == str(path):
            byte_reads.append(raw)
        return raw
    def sql_capture(*args, **kwargs):
        result = capture(*args, **kwargs)
        sql_cuts.append(result[0])
        return result
    monkeypatch.setattr(audit_helper.os, 'read', audit_read)
    monkeypatch.setattr(w.control.authority.helper, 'read_control_capture', sql_capture)
    authorization = arm_checkpoint(w)
    assert byte_reads == [b'original managed invocation']
    assert len(sql_cuts) == 2 and sql_cuts[0] == sql_cuts[1]
    assert authorization['binding'] == w.binding
    assert authorization['producer_sources'] == w.helper.producer_source_manifest(PREPARATION)
    assert audit_helper._identity(path.stat()) == audit_helper._identity(before)
    assert (w.directory / 'authorization.json').exists() and (w.base / 'armed.json').exists()
    assert all((w.directory / name).read_bytes() == raw for name, raw in w.records.items())
    with pytest.raises(FileExistsError), w.helper.ControlResumptionArm(w.binding, w.base):
        pytest.fail('worker audit acceptance enabled rearm')


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('mutation', ['root-owner', 'foreign-group', 'mode', 'hardlink', 'symlink', 'parent-write', 'parent-alias'])
def test_resumption_root_arm_refuses_untrusted_worker_audit_metadata_and_consumes_attempt(checkpoint, mutation):
    w = checkpoint
    path = w.control.authority.helper.AUDIT
    if mutation == 'root-owner':
        os.chown(path, 0, 0)
    elif mutation == 'foreign-group':
        os.chown(path, -1, path.stat().st_gid + 1)
    elif mutation == 'mode':
        path.chmod(0o664)
    elif mutation == 'hardlink':
        os.link(path, path.parent / 'alias')
    elif mutation == 'symlink':
        path.rename(path.parent / 'original')
        path.symlink_to(path.parent / 'original')
    elif mutation == 'parent-write':
        path.parent.chmod(0o777)
    else:
        alias = path.parent / 'alias'
        alias.symlink_to(path.parent, target_is_directory=True)
        w.control.authority.helper.AUDIT = alias / path.name
    with pytest.raises((AssertionError, OSError)):
        arm_checkpoint(w)
    assert (w.directory / 'authorization.started').exists()
    assert not (w.directory / 'authorization.json').exists() and not (w.base / 'armed.json').exists()
    with pytest.raises(FileExistsError), w.helper.ControlResumptionArm(w.binding, w.base):
        pytest.fail('untrusted audit enabled rearm')


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('mutation', ['append', 'inplace', 'truncate', 'replace'])
def test_resumption_root_arm_refuses_audit_mutation_across_closing_sql_without_rereading(checkpoint, monkeypatch, mutation):
    import playground_control_audit as audit_helper
    w = checkpoint
    path = w.control.authority.helper.AUDIT
    original = path.read_bytes()
    capture, read = w.control.authority.helper.read_control_capture, os.read
    cuts, byte_reads = [], []
    def audit_read(fd, size):
        raw = read(fd, size)
        if raw and os.readlink('/proc/self/fd/' + str(fd)) == str(path):
            byte_reads.append(raw)
        return raw
    def closing_capture(*args, **kwargs):
        result = capture(*args, **kwargs)
        cuts.append(result[0])
        if len(cuts) == 2:
            if mutation == 'append':
                with path.open('ab') as output:
                    output.write(b'new')
            elif mutation == 'inplace':
                with path.open('r+b') as output:
                    output.write(b'changed')
            elif mutation == 'truncate':
                with path.open('wb'):
                    pass
            else:
                replacement = path.parent / 'replacement'
                replacement.write_bytes(original)
                os.chown(replacement, path.stat().st_uid, path.stat().st_gid)
                replacement.chmod(0o644)
                replacement.replace(path)
        return result
    monkeypatch.setattr(audit_helper.os, 'read', audit_read)
    monkeypatch.setattr(w.control.authority.helper, 'read_control_capture', closing_capture)
    with pytest.raises(AssertionError):
        arm_checkpoint(w)
    assert len(cuts) == 2 and cuts[0] == cuts[1] and byte_reads == [original]
    assert not (w.directory / 'authorization.json').exists() and not (w.base / 'armed.json').exists()
    with pytest.raises(FileExistsError), w.helper.ControlResumptionArm(w.binding, w.base):
        pytest.fail('closing audit mutation enabled rearm')


def capture(worker):
    h, control = worker.helper, worker.control
    graph, observations = control.authority.helper.read_control_capture(control.authority.engine, 'proof_', control.authority.service, 'request')
    inputs = h.read_local_inputs(control.paths)
    raw = control.authority.helper.AUDIT.read_bytes()
    current = control.authority.helper.validate_captured_control_graph(graph, control.proof['authority']['applied'],
        journal_raw=inputs['journal'], applied_raw=inputs['applied'], audit_raw=raw,
        expected_audit=control.proof['authority']['managed_audit_sha256'], restart=True)
    local = control.authority.helper.captured_json(h.private_read(control.paths.status_file, modes=(0o644,)))
    code, body = control.http('/status.json')
    assert code == 200
    admission_path = control.paths.state_dir / 'admission.json'
    info = admission_path.stat()
    ready_code, ready_body = control.http('/health_check?ready=1')
    terminal_code, terminal_body = control.http('/api/package_update_status?request_id=request')
    close_graph, close_hosts = control.authority.helper.read_control_capture(control.authority.engine, 'proof_', control.authority.service, 'request')
    h.validate_coherent_control_window(graph, observations, close_graph, close_hosts)
    return {'authority': current, 'host_observations': observations, 'local_status': local,
            'http_status': json.loads(body), 'terminal_api': {'code': terminal_code, 'status': json.loads(terminal_body)},
            'admission': control.authority.helper.captured_json(h.private_read(admission_path, modes=(0o644,))),
            'admission_identity': {'device': info.st_dev, 'inode': info.st_ino},
            'ready': (control.paths.run_dir / 'ready').exists(), 'ready_http': {'code': ready_code, 'body': ready_body},
            'role_processes': local['role_processes'], 'local_inputs_sha256': {name: h.sha(value) for name, value in inputs.items()},
            'boot': boot('200')}


@pytest.fixture
def sealed_fixture(armed):
    worker = armed
    reconcile = worker.control.reconcile()
    status = worker.control.resume(reconcile)
    fd = os.open(worker.control.paths.state_dir / 'admission.json', os.O_RDONLY | os.O_NOFOLLOW)
    assert not os.get_inheritable(fd)  # Test-only retained inode, no lease or flock.
    try:
        cut = capture(worker)
        event = dict(cut, reconciliation=reconcile, resumption=status['publication'],
                     role_checks=cut['local_status']['role_health'], schema=cut['local_status']['database'],
                     nonce=worker.authorization['nonce'], session_id='e' * 32,
                     collection={'started_ns': 100, 'finished_ns': 200})
        raw = worker.control.authority.helper.AUDIT.read_bytes()
        worker.helper.validate_resumption_event(event, worker.control.proof['authority'], worker.authorization, raw)
        record = {'format': 1, 'binding': worker.binding,
                  'authorization_sha256': worker.helper.sha((worker.directory / 'authorization.json').read_bytes()),
                  'checkpoint_sha256': worker.authorization['checkpoint_sha256'], 'proof_sha256': worker.authorization['proof_sha256'],
                  'audit_sha256': worker.helper.sha(raw), 'event': event}
        # Fixture-only records, NOT the future producer or its publication commit.
        for name, value in {'resumption-event.json': worker.helper.canonical(record), 'resumption-audit.bin': raw}.items():
            path = worker.directory / name
            path.write_bytes(value)
            path.chmod(0o600)
        worker.cut, worker.event, worker.raw = cut, event, raw
        yield worker
    finally:
        os.close(fd)


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('resumed_control', ['process-boundary', 'root-wrapper'], indirect=True)
def test_resumption_arm_exact_event_and_real_periodic_live_cuts_never_rebase(sealed_fixture, monkeypatch):
    worker = sealed_fixture
    h, control = worker.helper, worker.control
    proof_bytes = h.canonical(control.proof)
    saved = {p.name: p.read_bytes() for p in worker.directory.iterdir()}
    with h.ControlResumptionChain(worker.binding, worker.base) as chain:
        authorization, event = h.read_authorized_event(chain, PREPARATION)
        assert authorization == worker.authorization and event == worker.event
        floor = h.validate_resumption_live(worker.cut, event, control.proof['authority'], authorization, worker.raw)
        installer = installation.Installation(control.authority.engine, lambda *_: False, 'proof_')
        monkeypatch.setattr(installer, '_now', lambda *_: datetime(2026, 10, 24, tzinfo=UTC))
        for sequence in (3, 4):
            durable_work.publish_live_status(installer, control.paths)
            current = capture(worker)
            assert 'reconciliation' not in current['local_status']['publication']
            floor = h.validate_resumption_live(current, event, control.proof['authority'], authorization, worker.raw, previous_hosts=floor)
            assert floor == {control.proof['authority']['claim']['host_id']: sequence}
            assert event['authority']['hosts'][0]['generation'] == 2
            with pytest.raises(AssertionError, match='first host generation'):
                control.readback(True)  # Ordinary current proof remains strict.
        assert h.read_authorized_event(chain, PREPARATION)[1] == event
    assert h.canonical(control.proof) == proof_bytes
    assert h.read_local_inputs(control.paths) == worker.inputs
    assert all((worker.directory / name).read_bytes() == raw for name, raw in saved.items())
    assert not (worker.directory / 'resumption-complete.json').exists()
    with pytest.raises(FileExistsError), h.ControlResumptionArm(worker.binding, worker.base):
        pytest.fail('authorization rearmed')


EVENT_MUTATIONS = [
    (['authority', 'hosts', 0, 'generation'], 3), (['reconciliation', 'host_generation'], 2),
    (['reconciliation', 'runtime_generation'], 3), (['reconciliation', 'local_receipt_bound'], False),
    (['resumption', 'local_attempt_id'], 'foreign'), (['resumption', 'local_applied_revision_id'], 'foreign'),
    (['resumption', 'host_generation'], True), (['nonce'], 'f' * 64), (['session_id'], 'bad'),
    (['boot', 'pid1_start_tick'], '100'), (['boot', 'euid'], 33), (['boot', 'pid'], True),
    (['authority', 'claim', 'runtime_generation'], 3), (['authority', 'receipt', 'child_safe'], False),
    (['authority', 'attempt_ids'], ['attempt', 'extra']), (['authority', 'ownership'], {}),
    (['authority', 'environment', 'runtime_generation'], 6), (['authority', 'environment', 'input_generation'], 2),
    (['authority', 'journal_schema_sha256'], 'f' * 64), (['authority', 'published_bundle', 'digest'], 'f' * 64),
    (['local_inputs_sha256', 'reported'], 'f' * 64), (['ready'], False), (['ready_http', 'code'], 400),
    (['admission', 'consumers'], 1), (['role_processes', 'web'], []),
    (['local_status', 'publication', 'host_generation'], 3), (['http_status', 'publication', 'host_generation'], 3),
    (['http_status', 'normal_ready'], 1), (['http_status', 'host_generation'], 3),
    (['local_status', 'runtime_kind'], 'unknown'), (['http_status', 'local_receipt_bound'], False),
    (['terminal_api', 'status', 'attempt_phase'], 'succeeded'),
    (['host_observations', 0, 'observation', 'host_generation'], True), (['schema', 'status'], 'incompatible'),
    (['collection', 'finished_ns'], 5_000_000_101),
]


def replace(value, path, changed):
    target = value
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = changed


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('path,value', EVENT_MUTATIONS)
def test_resumption_event_refuses_independent_immutable_boot_projection_and_audit_changes(sealed_fixture, path, value):
    w = sealed_fixture
    # JSON roundtrip breaks producer aliases so every falsification is independent.
    event = json.loads(w.helper.canonical(w.event))
    replace(event, path, value)
    with pytest.raises((AssertionError, KeyError, ValueError, TypeError)):
        w.helper.validate_resumption_event(event, w.control.proof['authority'], w.authorization, w.raw)


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('target', ['boot', 'admission', 'roles', 'host-regression', 'mixed-publication', 'environment', 'terminal', 'private-bytes'])
def test_resumption_live_refuses_discontinuity_not_healthy_periodic_advancement(sealed_fixture, target):
    w = sealed_fixture
    current = json.loads(w.helper.canonical(w.cut))
    if target == 'boot':
        current['boot']['pid1_start_tick'] = '300'
    elif target == 'admission':
        current['admission_identity']['inode'] += 1
    elif target == 'roles':
        current['role_processes']['web'] = [['999', '1000']]
    elif target == 'mixed-publication':
        current['http_status']['publication']['host_generation'] = 3
    elif target == 'environment':
        current['authority']['environment_full_snapshot_sha256'] = 'f' * 64
    elif target == 'terminal':
        current['terminal_api']['status']['candidate_id'] = 'foreign'
    elif target == 'private-bytes':
        current['local_inputs_sha256']['journal'] = 'f' * 64
    with pytest.raises(AssertionError):
        w.helper.validate_resumption_live(current, w.event, w.control.proof['authority'], w.authorization, w.raw,
            previous_hosts={w.control.proof['authority']['claim']['host_id']: 3} if target == 'host-regression' else None)


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('name,mutation', [
    ('authorization.json', 'missing'), ('authorization.json', 'duplicate'), ('authorization.json', 'mode'),
    ('authorization.json', 'owner'), ('authorization.json', 'symlink'), ('authorization.json', 'hardlink'),
    ('authorization.json', 'oversized'), ('authorization.json', 'noncanonical'),
    ('authorization.started', 'changed'), ('armed.json', 'changed'), ('armed.json', 'symlink'),
    ('armed.json', 'hardlink'), ('armed.json', 'owner'), ('armed.json', 'mode'), ('armed.json', 'duplicate'),
    ('resumption-event.json', 'missing'), ('resumption-event.json', 'duplicate'), ('resumption-event.json', 'oversized'),
    ('resumption-event.json', 'changed'), ('resumption-event.json', 'symlink'), ('resumption-event.json', 'hardlink'),
    ('resumption-event.json', 'owner'), ('resumption-event.json', 'mode'), ('resumption-event.json', 'noncanonical'),
    ('resumption-audit.bin', 'changed'), ('resumption-audit.bin', 'hardlink'), ('resumption-audit.bin', 'mode'),
    ('resumption-audit.bin', 'owner'),
    ('checkpoint-complete.json', 'changed'),
])
def test_resumption_private_reader_refuses_untrusted_partial_or_changed_records(sealed_fixture, tmp_path, name, mutation):
    w = sealed_fixture
    path = (w.base if name == 'armed.json' else w.directory) / name
    if mutation == 'missing':
        path.unlink()
    elif mutation == 'duplicate':
        path.write_bytes(path.read_bytes()[:-1] + b',"format":1}')
    elif mutation == 'oversized':
        path.write_bytes(b' ' * (w.helper.MAX_BYTES + 1))
    elif mutation == 'noncanonical':
        path.write_bytes(path.read_bytes() + b'\n')
    elif mutation == 'changed':
        path.write_bytes(b'{}')
    elif mutation == 'mode':
        path.chmod(0o644)
    elif mutation == 'owner':
        os.chown(path, 33, 33)
    elif mutation == 'hardlink':
        os.link(path, tmp_path / 'alias')
    else:
        copied = tmp_path / 'alias'
        copied.write_bytes(path.read_bytes())
        copied.chmod(0o600)
        path.unlink()
        path.symlink_to(copied)
    with pytest.raises((AssertionError, ValueError, OSError, KeyError)):
        with w.helper.ControlResumptionChain(w.binding, w.base) as chain:
            w.helper.read_authorized_event(chain, PREPARATION)
    assert not (w.directory / 'resumption-complete.json').exists()


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('field', ['binding', 'authorization_sha256', 'checkpoint_sha256', 'proof_sha256', 'audit_sha256', 'foreign-field'])
def test_resumption_private_event_cannot_be_spliced_into_another_authorization(sealed_fixture, field):
    w = sealed_fixture
    path = w.directory / 'resumption-event.json'
    value = json.loads(path.read_bytes())
    value[field] = dict(w.binding, container_id='f' * 64) if field == 'binding' else 'f' * 64
    path.write_bytes(w.helper.canonical(value))
    with w.helper.ControlResumptionChain(w.binding, w.base) as chain, pytest.raises(AssertionError):
        w.helper.read_authorized_event(chain, PREPARATION)


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
def test_resumption_actual_admission_replacement_and_sql_commit_window_are_refused(sealed_fixture):
    from docassemble_executor.admission import Admission
    w = sealed_fixture
    old = deepcopy(w.cut)
    Admission(w.control.paths.state_dir).close('native closure')
    Admission(w.control.paths.state_dir).open(consumers=True)
    current = capture(w)
    assert current['admission'] == old['admission'] and current['admission_identity'] != old['admission_identity']
    with pytest.raises(AssertionError, match='epoch'):
        w.helper.validate_resumption_live(current, w.event, w.control.proof['authority'], w.authorization, w.raw)
    with pytest.raises(AssertionError, match='coherent window'):
        w.helper.validate_coherent_control_window({'hosts': old['authority']['hosts']}, old['host_observations'],
            {'hosts': [{'id': 'other', 'generation': 3}]}, old['host_observations'])


def test_resumption_arm_requires_root_without_creating_a_directory(helper, tmp_path):
    if os.geteuid() == 0:
        pytest.skip('native nonroot refusal is exercised separately')
    binding = {'run_id': 'a' * 32, 'container_id': 'b' * 64, 'source_sha256': 'c' * 64, 'zip_sha256': 'd' * 64}
    with pytest.raises(AssertionError, match='requires root'):
        helper.ControlResumptionArm(binding, tmp_path / 'absent')
    assert not (tmp_path / 'absent').exists()


def test_captured_authority_preserves_original_shape_digest_and_never_rereads(authority, monkeypatch):
    import playground_control_handoff as handoff
    h = authority.helper
    graph, observations = h.read_control_capture(authority.engine, 'proof_', authority.service, 'request')
    assert graph['hosts'] == [{'id': 'host', 'generation': 2}]
    assert observations[0]['observation'] == {} and set(observations[0]) == {'id', 'generation', 'observation'}
    journal, applied, audit = (authority.paths.journal_file.read_bytes(), authority.paths.applied_file.read_bytes(), h.AUDIT.read_bytes())
    expected = deepcopy(authority.expected)
    def forbidden(*args, **kwargs):
        pytest.fail('captured-input validator performed filesystem IO')
    monkeypatch.setattr(h, 'private_read', forbidden)
    monkeypatch.setattr(h, 'AUDIT', SimpleNamespace(read_bytes=forbidden))
    current = h.validate_captured_control_graph(graph, authority.applied,
        journal_raw=journal, applied_raw=applied, audit_raw=audit, expected_audit=expected['managed_audit_sha256'])
    assert set(current) == handoff.AUTHORITY_FIELDS and current == expected
    assert handoff.sha(handoff.canonical(current)) == handoff.sha(handoff.canonical(expected))
    observations[0]['observation']['arbitrary_periodic_field'] = 'supplemental'
    assert graph['hosts'] == expected['hosts'] and current == expected
    monkeypatch.setattr(h, 'MAX_BYTES', 1)
    with pytest.raises(AssertionError, match='host observations exceed bound'):
        h.read_control_capture(authority.engine, 'proof_', authority.service, 'request')


@pytest.mark.parametrize('raw', [
    b'{', b'{"a":1,"a":2}', b'{"a":NaN}', b'{"a":Infinity}', b'{"a":-Infinity}', b'[]',
    b'{"a":1e999}', b'{"a":-1e999}', b'{"a":1e+999}',
    b'{"a":{"nested":[1e999]}}', b'{"a":[{"nested":-1e999}]}',
    b'{"a":{"nested":[NaN]}}', b'{"a":[{"nested":-Infinity}]}',
])
def test_captured_product_json_refuses_malformed_duplicate_and_nonfinite(helper, raw):
    with pytest.raises((AssertionError, ValueError)):
        helper.authority.captured_json(raw)


@pytest.mark.parametrize('raw', [
    b'{ "a": 1e308 }\n', b'{"nested": [ {"a": -1e308} ]}',
    b'{ "nested": [1, 2.0, true, null, {"a": 1e+2}] }\n',
])
def test_captured_product_json_accepts_finite_noncanonical_product_formatting(helper, raw):
    value = helper.authority.captured_json(raw)
    assert value == json.loads(raw) and helper.canonical(value) != raw


@pytest.mark.parametrize('raw', [
    b'prefix', b'prefix0\t--version\n0\t--version\n', b'changed0\t--version\n',
    b'prefix33\t--version\n', b'prefix0\t--version extra\n', b'prefix0\t--version\r\n',
    b'prefix0\t--version', b'prefix0\t--version\ntrailing',
    b'prefix0\tsync --frozen\n0\t--version\n', b'prefix0\t--version\n0\tlock\n',
])
def test_captured_resumption_audit_requires_exact_prefix_and_single_root_version(helper, raw):
    with pytest.raises(AssertionError):
        helper.authority.validate_control_audit(raw, helper.sha(b'prefix'), restart=True)


def test_captured_resumption_audit_truthful_digest_non_utf8_and_size(helper, monkeypatch):
    raw = b'original\xff\r\n0\t--version\n'
    assert helper.authority.validate_control_audit(raw, helper.sha(b'original\xff\r\n'), restart=True) == helper.sha(raw)
    monkeypatch.setattr(helper.authority, 'MAX_BYTES', 1)
    with pytest.raises(AssertionError, match='bound'):
        helper.authority.validate_control_audit(raw)
    with pytest.raises(AssertionError, match='bound'):
        helper.authority.captured_json(b'{}')


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('target', ['source', 'manifest-digest', 'manifest-path', 'preboot', 'image', 'authority',
                                    'private-reported', 'private-host', 'audit', 'claim-host', 'checkpoint', 'locator'])
def test_resumption_failed_arm_consumes_run_before_preflight_and_cannot_be_repaired(checkpoint, target):
    w = checkpoint
    h, control = w.helper, w.control
    args = {'preparation': PREPARATION, 'preboot': boot(), 'image_id': 'd' * 64,
            'producer_sources': h.producer_source_manifest(PREPARATION)}
    if target == 'source':
        w.binding['source_sha256'] = 'f' * 64
    elif target == 'manifest-digest':
        args['producer_sources'][h.SOURCE_PATHS[0]] = 'f' * 64
    elif target == 'manifest-path':
        args['producer_sources']['../alias'] = args['producer_sources'].pop(h.SOURCE_PATHS[0])
    elif target == 'preboot':
        args['preboot']['pid'] = 2
    elif target == 'image':
        args['image_id'] = 'sha256:not-an-image'
    elif target == 'authority':
        with control.authority.engine.begin() as conn:
            conn.execute(update(control.authority.tables['environment_state']).values(input_generation=2))
    elif target.startswith('private'):
        (control.paths.state_dir / ('publication-reported.json' if target == 'private-reported' else 'installation-host.json')).write_bytes(b'{}')
    elif target == 'audit':
        control.authority.helper.AUDIT.write_bytes(b'changed')
    elif target == 'claim-host':
        with control.authority.engine.begin() as conn:
            conn.execute(control.authority.tables['host_environment'].insert().values(
                id=control.proof['authority']['claim']['host_id'], generation=1, observation={}))
    elif target == 'checkpoint':
        (w.directory / 'checkpoint-complete.json').write_bytes(b'{}')
    elif target == 'locator':
        (w.base / 'armed.json').write_bytes(b'{}')
        (w.base / 'armed.json').chmod(0o600)
    with pytest.raises((AssertionError, KeyError, FileExistsError)):
        with h.ControlResumptionArm(w.binding, w.base) as chain:
            chain.arm(control.authority.engine, 'proof_', control.paths, control.authority.service, **args)
    assert (w.directory / 'authorization.started').exists()
    assert not (w.directory / 'restart.started').exists()
    assert not (w.directory / 'resumption-complete.json').exists()
    if target != 'locator':
        assert not (w.base / 'armed.json').exists()
    with pytest.raises((FileExistsError, AssertionError)), h.ControlResumptionArm(w.binding, w.base):
        pytest.fail('failed arm reused')


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
def test_resumption_failed_arm_cannot_retry_in_same_open_chain(checkpoint):
    w = checkpoint
    args = {'preparation': PREPARATION, 'preboot': boot(), 'image_id': 'invalid',
            'producer_sources': w.helper.producer_source_manifest(PREPARATION)}
    with w.helper.ControlResumptionArm(w.binding, w.base) as chain:
        with pytest.raises(AssertionError):
            chain.arm(w.control.authority.engine, 'proof_', w.control.paths, w.control.authority.service, **args)
        args['image_id'] = 'd' * 64
        with pytest.raises(AssertionError, match='consumed'):
            chain.arm(w.control.authority.engine, 'proof_', w.control.paths, w.control.authority.service, **args)
    assert not (w.directory / 'authorization.json').exists()


@pytest.mark.parametrize('rows', [
    [{'id': 'host', 'generation': True}], [{'id': 'host', 'generation': 0}],
    [{'id': 'host', 'generation': -1}], [{'id': 'host', 'generation': '2'}],
    [{'id': 'host', 'generation': 2.0}], [{'id': '', 'generation': 2}],
    [{'id': 'host', 'generation': 2}, {'id': 'host', 'generation': 3}],
])
def test_resumption_host_sequences_are_strict_positive_and_ids_unique(helper, rows):
    with pytest.raises(AssertionError):
        helper._hosts(rows)


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('path,value', [
    (['nonce'], 'f' * 64), (['image_id'], 'not-a-digest'),
    (['checkpoint_sha256'], 'f' * 64), (['proof_sha256'], 'f' * 64), (['started_sha256'], 'f' * 64),
    (['binding', 'container_id'], 'f' * 64), (['binding', 'source_sha256'], 'f' * 64),
    (['binding', 'run_id'], 'f' * 32), (['binding', 'zip_sha256'], 'f' * 64),
    (['producer_sources', 'uv-experiment/preparation/playground_control_resumption.py'], 'f' * 64),
    (['local_inputs_sha256', 'installation_host'], 'f' * 64),
])
def test_resumption_authorization_replay_or_source_binding_changes_fail_private_reader(sealed_fixture, path, value):
    w = sealed_fixture
    authorization_path = w.directory / 'authorization.json'
    changed = json.loads(authorization_path.read_bytes())
    replace(changed, path, value)
    authorization_path.write_bytes(w.helper.canonical(changed))
    with w.helper.ControlResumptionChain(w.binding, w.base) as chain, pytest.raises(AssertionError):
        w.helper.read_authorized_event(chain, PREPARATION)


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('mutation', ['missing-lock', 'lock-mode', 'base-symlink', 'base-mode', 'run-symlink', 'run-mode', 'concurrent', 'replaced'])
def test_resumption_chain_open_uses_existing_trusted_directory_and_exclusive_lock(checkpoint, tmp_path, mutation):
    w = checkpoint
    if mutation == 'concurrent':
        with w.helper.ControlResumptionChain(w.binding, w.base):
            with pytest.raises(BlockingIOError), w.helper.ControlResumptionChain(w.binding, w.base):
                pytest.fail('concurrent private reader acquired exclusive chain lock')
        return
    if mutation == 'replaced':
        with w.helper.ControlResumptionChain(w.binding, w.base) as chain:
            w.directory.rename(tmp_path / 'old')
            w.directory.mkdir(mode=0o700)
            with pytest.raises(AssertionError, match='replaced'):
                chain._paths()
        return
    if mutation == 'missing-lock':
        (w.directory / 'lock').unlink()
    elif mutation == 'lock-mode':
        (w.directory / 'lock').chmod(0o644)
    elif mutation.endswith('mode'):
        (w.base if mutation == 'base-mode' else w.directory).chmod(0o755)
    else:
        path = w.base if mutation == 'base-symlink' else w.directory
        path.rename(tmp_path / 'alias')
        path.symlink_to(tmp_path / 'alias')
    with pytest.raises((OSError, AssertionError)), w.helper.ControlResumptionChain(w.binding, w.base):
        pytest.fail('untrusted or missing existing chain accepted')


def test_resumption_source_manifest_fixed_paths_refuse_alias_and_size(helper, tmp_path):
    # External repository fixture: test injection only, never an environment path.
    for name in helper.SOURCE_PATHS:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'source')
    preparation = tmp_path / 'uv-experiment/preparation'
    declaration = 'uv-experiment/fixture/executor/docassemble_executor/resumption_sources.py'
    (tmp_path / declaration).write_bytes((ROOT / declaration).read_bytes())
    manifest = helper.producer_source_manifest(preparation)
    expected = {name: helper.sha(b'source') for name in helper.SOURCE_PATHS}
    expected[declaration] = helper.sha((ROOT / declaration).read_bytes())
    assert manifest == expected
    path = tmp_path / helper.SOURCE_PATHS[0]
    os.link(path, tmp_path / 'alias')
    with pytest.raises(AssertionError):
        helper.producer_source_manifest(preparation)
    (tmp_path / 'alias').unlink()
    path.write_bytes(b's' * (helper.MAX_BYTES + 1))
    with pytest.raises(AssertionError):
        helper.producer_source_manifest(preparation)
    path.unlink()
    path.symlink_to(tmp_path / helper.SOURCE_PATHS[1])
    with pytest.raises(OSError):
        helper.producer_source_manifest(preparation)


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('kind', ['event', 'live'])
@pytest.mark.parametrize('projection', ['local_status', 'http_status'])
@pytest.mark.parametrize('field', ['host_generation', 'runtime_generation', 'normal_ready', 'active'])
def test_resumption_publication_equality_refuses_independently_decoded_numeric_boolean_aliases(
        sealed_fixture, monkeypatch, kind, projection, field):
    w = sealed_fixture
    proof_raw = w.helper.canonical(w.control.proof)
    event = json.loads(w.helper.canonical(w.event))
    if kind == 'live':
        installer = installation.Installation(w.control.authority.engine, lambda *_: False, 'proof_')
        monkeypatch.setattr(installer, '_now', lambda *_: datetime(2026, 10, 24, tzinfo=UTC))
        durable_work.publish_live_status(installer, w.control.paths)
        cut = json.loads(w.helper.canonical(capture(w)))
        w.helper.validate_resumption_live(cut, event, w.control.proof['authority'], w.authorization, w.raw)
    else:
        cut = event
    publication = cut[projection]['publication']
    original = publication[field]
    publication[field] = int(original) if type(original) is bool else float(original)
    assert publication[field] == original and type(publication[field]) is not type(original)
    with pytest.raises(AssertionError, match='mixed SQL/local/HTTP publication'):
        if kind == 'event':
            w.helper.validate_resumption_event(cut, w.control.proof['authority'], w.authorization, w.raw)
        else:
            w.helper.validate_resumption_live(cut, event, w.control.proof['authority'], w.authorization, w.raw)
    assert w.helper.canonical(w.control.proof) == proof_raw


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
def test_resumption_event_resumed_publication_equality_refuses_boolean_integer_alias(sealed_fixture):
    w = sealed_fixture
    event = json.loads(w.helper.canonical(w.event))
    assert event['resumption']['active'] is False
    event['resumption']['active'] = 0
    with pytest.raises(AssertionError, match='resumption publication changed'):
        w.helper.validate_resumption_event(event, w.control.proof['authority'], w.authorization, w.raw)


@pytest.mark.parametrize('field,value', [('host_generation', 2.0), ('normal_ready', 1), ('active', 0)])
def test_resumption_coherent_control_window_refuses_nested_publication_type_aliases(helper, field, value):
    graph = {'hosts': [{'id': 'host', 'generation': 2}]}
    first = [{'id': 'host', 'generation': 2,
              'observation': {'host_generation': 2, 'normal_ready': True, 'active': False}}]
    second = json.loads(helper.canonical(first))
    second[0]['observation'][field] = value
    assert first == second
    with pytest.raises(AssertionError, match='coherent window'):
        helper.validate_coherent_control_window(graph, first, graph, second)


@pytest.fixture
def source_repository(helper, tmp_path):
    """Same bytes in an external repository; no in-test mutation of the checkout."""
    root = tmp_path / 'repository'
    paths = set(PREPARATION.glob('*.py')) | {PREPARATION.parent / 'run-playground-install-proof.py'}
    paths |= {ROOT / name for name in helper.SOURCE_PATHS}
    paths |= {PREPARATION.parent / 'proof_resources.py', ROOT / 'docassemble_webapp/docassemble/webapp/files/savedfile.py'}
    paths |= {PREPARATION.parent / 'fixture' / name for name in ('Dockerfile', 'image-build.sh', 'package_control_resumption.py', 'playground-tooling-wheels.txt')}
    paths |= {ROOT / 'Docker/managed' / name for name in ('image-construction.sh', 'materialize_wheels.py', 'generate_manifest.py')}
    paths |= {PREPARATION.parent / 'executor' / name for name in ('pyproject.toml', 'uv.lock')}
    for original in paths:
        path = root / original.relative_to(ROOT)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(original.read_bytes())
        path.chmod(0o644)
    return root / 'uv-experiment/preparation'


def test_resumption_source_sha256_preserves_original_keys_canonical_algorithm_and_repository_modes(helper, source_repository):
    names = ('playground_install_proof.py', 'playground_control_handoff.py', 'playground_control_authority.py',
             'playground_control_readiness.py', 'playground_control_resumption.py', 'playground_control_collector.py', 'playground_control_live.py',
             'playground_control_restart.py', 'playground_browser_session.py', 'playground_proof_timing.py', 'playground_exec_witness.py',
             'playground_runtime_quiescence.py', 'playground_fixture.py', 'response_payload.py', 'image_bridge_proof.py')
    files = {name: helper.sha((source_repository / name).read_bytes()) for name in names}
    files['run-playground-install-proof.py'] = helper.sha((source_repository.parent / 'run-playground-install-proof.py').read_bytes())
    root = source_repository.parent.parent
    files.update({name: helper.sha((root / name).read_bytes()) for name in helper.SOURCE_PATHS})
    files['proof_resources.py'] = helper.sha((source_repository.parent / 'proof_resources.py').read_bytes())
    files['core_recovery_retry_proof.py'] = helper.sha((source_repository / 'core_recovery_retry_proof.py').read_bytes())
    for name in ('Dockerfile', 'image-build.sh', 'package_control_resumption.py', 'playground-tooling-wheels.txt'):
        files['fixture/' + name] = helper.sha((source_repository.parent / 'fixture' / name).read_bytes())
    for name in ('image-construction.sh', 'materialize_wheels.py', 'generate_manifest.py'):
        files['Docker/managed/' + name] = helper.sha((root / 'Docker/managed' / name).read_bytes())
    for name in ('pyproject.toml', 'uv.lock'):
        files['executor/' + name] = helper.sha((source_repository.parent / 'executor' / name).read_bytes())
    files['playground-generator'] = helper.sha((root / 'docassemble_webapp/docassemble/webapp/files/savedfile.py').read_bytes())
    assert helper.source_sha256(source_repository) == helper.sha(helper.canonical(files))
    assert helper.source_sha256(source_repository) == helper.source_sha256(PREPARATION)
    assert helper.producer_source_manifest(source_repository) == helper.producer_source_manifest(PREPARATION)
    # Root/0600 belongs to proof records, not repository sources. Exercise both UIDs.
    source = source_repository / names[0]
    source.chmod(0o664)
    if os.geteuid() == 0:
        os.chown(source, 1001, 1001)
    assert helper.source_sha256(source_repository) == helper.sha(helper.canonical(files))


@contextmanager
def source_read_deadline():
    """A FIFO regression fails the actual operation rather than hanging the suite."""
    def expired(*_):
        raise RuntimeError('source reader blocked on nonregular input')
    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, 3)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('operation', ['arm', 'event-reader'])
@pytest.mark.parametrize('source', ['aggregate-only', 'manifest-only', 'aggregate-runner'])
@pytest.mark.parametrize('mutation', ['symlink', 'hardlink', 'fifo', 'symlink-fifo', 'directory', 'oversized',
                                    'replaced', 'parent-replaced', 'changed'])
def test_resumption_arm_and_event_reader_refuse_aliased_nonregular_oversized_or_replaced_sources(
        authority, request, operation, source, mutation, source_repository, monkeypatch, tmp_path):
    # Request the real lifecycle needed by this endpoint, not a helper-only check.
    w = request.getfixturevalue('checkpoint' if operation == 'arm' else 'sealed_fixture')
    h, preparation = w.helper, source_repository
    assert h.source_sha256(preparation) == w.binding['source_sha256']
    manifest = h.producer_source_manifest(preparation)
    if operation == 'event-reader':
        with h.ControlResumptionChain(w.binding, w.base) as chain:
            assert h.read_authorized_event(chain, preparation)[1] == w.event
    source_path = {
        'aggregate-only': preparation / 'playground_install_proof.py',
        'manifest-only': preparation.parent.parent / h.SOURCE_PATHS[3],
        'aggregate-runner': preparation.parent / 'run-playground-install-proof.py',
    }[source]
    raw = source_path.read_bytes()
    if mutation == 'symlink':
        alias = tmp_path / 'alias'
        alias.write_bytes(raw)
        source_path.unlink()
        source_path.symlink_to(alias)
    elif mutation == 'hardlink':
        os.link(source_path, tmp_path / 'alias')
    elif mutation in ('fifo', 'symlink-fifo'):
        source_path.unlink()
        if mutation == 'fifo':
            os.mkfifo(source_path)
        else:
            alias = tmp_path / 'fifo'
            os.mkfifo(alias)
            source_path.symlink_to(alias)
    elif mutation == 'directory':
        source_path.unlink()
        source_path.mkdir()
    elif mutation == 'oversized':
        with source_path.open('wb') as output:
            output.truncate(h.MAX_BYTES + 1)
    bad_info = source_path.stat()
    bad_identity = (bad_info.st_dev, bad_info.st_ino)
    real_read, changed = os.read, False
    def guarded_read(fd, count):
        nonlocal changed
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != bad_identity:
            return real_read(fd, count)
        if mutation in ('hardlink', 'fifo', 'symlink-fifo', 'directory', 'oversized'):
            pytest.fail('source reader attempted IO before refusing unsafe metadata')
        chunk = real_read(fd, count)
        if chunk and not changed:
            changed = True
            if mutation == 'replaced':
                source_path.rename(tmp_path / 'retired-source')
                source_path.write_bytes(raw)
            elif mutation == 'parent-replaced':
                retired = tmp_path / 'retired-parent'
                source_path.parent.rename(retired)
                shutil.copytree(retired, source_path.parent)
            elif mutation == 'changed':
                source_path.write_bytes(raw + b'\n# changed during read\n')
        return chunk
    monkeypatch.setattr(os, 'read', guarded_read)
    with source_read_deadline(), pytest.raises((AssertionError, OSError)):
        if operation == 'arm':
            with h.ControlResumptionArm(w.binding, w.base) as chain:
                chain.arm(w.control.authority.engine, 'proof_', w.control.paths, w.control.authority.service,
                    preparation=preparation, preboot=boot(), image_id='d' * 64, producer_sources=manifest)
        else:
            with h.ControlResumptionChain(w.binding, w.base) as chain:
                h.read_authorized_event(chain, preparation)
    if operation == 'arm':
        assert (w.directory / 'authorization.started').exists()
        assert not (w.directory / 'authorization.json').exists() and not (w.base / 'armed.json').exists()
    assert not (w.directory / 'resumption-complete.json').exists()
