"""Successor readback against native controller, boot and admission producers."""
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
import hashlib
import json
from types import SimpleNamespace
import urllib.error
import urllib.request

import pytest
from docassemble.base.managed_records import preparation_tables
from docassemble_executor import controller
from docassemble_executor.admission import Admission, start_ingress
from docassemble_executor.journal import Journal, Operation
from docassemble_executor.paths import ExecutorPaths
from docassemble_executor.roles import INFRASTRUCTURE_ROLES, RUNTIME_ROLES, RoleCheck
from docassemble_executor.state import AppliedState, DesiredState
from sqlalchemy import MetaData, create_engine
from playground_overlay_fixture import ROOT
from test_playground_control_authority import authority
from test_playground_proof_timing import proof_functions


def normal_control_context(paths, journal, applied):
    """Only external role observations are doubled; the status writer is real."""
    context = controller.Context(paths, journal, DesiredState(applied.revision, applied.core_baseline),
                                 applied, {}, {}, None)
    checks = [RoleCheck(name, True, 'native external observation', [[str(100 + i), '1000']])
              for i, name in enumerate(RUNTIME_ROLES + INFRASTRUCTURE_ROLES)]
    controller._write_status(context, 'normal', role_checks=checks)
    return context, checks


@pytest.fixture
def published_control(tmp_path, monkeypatch):
    from docassemble_executor import boot_observation, health, installation, inventory, rollback_schema, roles
    from docassemble_executor.alembic_probe import SchemaCheck
    from docassemble_executor.status import write_status

    for name in ('DA_QUALIFIED_IMAGE_BASELINE', 'DA_DURABLE_WORK_STORE', 'UV_BINARY'):
        monkeypatch.delenv(name, raising=False)
    paths = replace(ExecutorPaths.from_env(), state_dir=tmp_path / 'state', run_dir=tmp_path / 'run',
                    status_file=tmp_path / 'status.json', journal_file=tmp_path / 'journal.json')
    paths.state_dir.mkdir()
    paths.run_dir.mkdir()
    snapshot = {'target': {'python': '3.14'}, 'image_baseline': {'digest': 'b' * 64},
                'core': {'bundle': 'external-core'}, 'schema_mode': 'unchanged',
                'publication': {'result': {'bundle': {'digest': 'd' * 64,
                                                     'inventory': {'docassemble-scratch26': {'version': '1'}}}}}}
    host = boot_observation.installation_host_id(paths)
    claim = installation.InstallationClaim('attempt', 'revision', 1, host, 2, snapshot)
    receipt = {'identity': claim.identity, 'outcome': 'applied-normal', 'normal_verified': True,
               'child_safe': True, 'mutation_started': True,
               'readiness': {'schema_verified': True, 'roles': sorted(RUNTIME_ROLES + INFRASTRUCTURE_ROLES)},
               'failure': None, 'inventory': {'docassemble-scratch26': '1'}}
    journal = Journal(operation=Operation(claim.attempt_id, 'published-apply', claim.revision_id, binding=claim.identity),
                      attempt_result=receipt)
    journal.record_verified(claim.revision_id)
    journal.save(paths.journal_file)
    applied = AppliedState(claim.revision_id, 'core')
    context, checks = normal_control_context(paths, journal, applied)
    admission = Admission(paths.state_dir)
    admission.open(consumers=True)
    ingress = start_ingress(0, 0, admission, lambda: controller.status(paths))
    metadata = MetaData()
    tables = preparation_tables('readback_', metadata)
    engine = create_engine('sqlite://')
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(tables['environment_state'].insert(), {'id': 1, 'managed': True,
            'desired_revision_id': claim.revision_id, 'runtime_generation': claim.runtime_generation,
            'active_attempt_id': claim.attempt_id,
            'publication_generation': 1, 'input_generation': 1, 'target_generation': 1,
            'snapshot': {'runtime': {'kind': 'unknown', 'inventory': {}}}})
        connection.execute(tables['revision'].insert(), {'id': claim.revision_id, 'snapshot': snapshot})
        connection.execute(tables['installation_attempt'].insert(), {'id': claim.attempt_id,
            'revision_id': claim.revision_id, 'record': {'phase': 'running', 'claim': claim.identity}})
        connection.execute(tables['candidate'].insert(), {'id': 'candidate', 'requester_id': '1', 'operation': 'add',
            'request_digest': 'input', 'state': 'published', 'inputs': {}, 'fence': 1,
            'publication_generation': 1, 'input_generation': 1, 'target_generation': 1, 'runtime_generation': 1})
        connection.execute(tables['publication_result'].insert(), {'actor_id': '1', 'key': 'routine:request',
            'candidate_id': 'candidate', 'revision_id': claim.revision_id, 'attempt_id': claim.attempt_id,
            'request_digest': 'input'})
    # SQLite substitutes only PostgreSQL construction and the database clock.
    observer = boot_observation.BootObservation.__new__(boot_observation.BootObservation)
    observer.engine, observer.tables, observer.prefix = engine, tables, 'readback_'
    observer._now = lambda _: datetime.now(UTC)
    installer = installation.Installation.__new__(installation.Installation)
    installer.engine, installer.tables, installer.prefix = engine, tables, 'readback_'
    assert installer.report_terminal(receipt) == 'reported'
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    (bundle / 'installed-material.json').write_text('{}')
    monkeypatch.setattr(installation.Installation, '__init__', lambda *args: None)
    monkeypatch.setattr(installation.InstallationPoller, '_gates', lambda *args, **kwargs: bundle)
    monkeypatch.setattr(inventory, 'verify_environment', lambda *args: SimpleNamespace(ok=True))
    monkeypatch.setattr(rollback_schema, 'check_rollback_schema', lambda *args: SchemaCheck('compatible', 'external schema'))
    monkeypatch.setattr(health, 'probe_runtime', lambda *args: health.ProbeResult(True))
    monkeypatch.setattr(controller, '_start_web', lambda *args, **kwargs: True)
    monkeypatch.setattr(roles, 'prepare_roles', lambda *args: checks)
    def resume():
        monkeypatch.setenv('DA_DURABLE_WORK_STORE', str(tmp_path / 'store'))
        monkeypatch.setenv('DA_QUALIFIED_IMAGE_BASELINE', str(tmp_path / 'baseline'))
        observation = observer.reconcile(host, journal, applied)
        assert observation['local_receipt_bound'] is True and observation['normal_ready'] is False
        result = boot_observation.resume_published_boot(context, observer, observation, dict(observation, mode='maintenance'))
        assert result['reconciliation'] == 'resumed-normal' and result['normal_ready'] is True
        return result
    def request(path, **kwargs):
        try:
            response = urllib.request.urlopen('http://127.0.0.1:' + str(ingress.server_port) + path, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.code, response.read().decode()
    site = tmp_path / 'site'
    site.mkdir()
    catalog = {'docassemble-qualified26': {'slot': 'a' * 32}}
    (site / 'active.json').write_text(json.dumps(catalog))
    archive = tmp_path / 'Scratch26.zip'
    archive.write_bytes(b'original ZIP observation')
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    authority = {'original_zip_sha256': digest, 'applied': {'request_id': 'request',
                                                          'revision_id': claim.revision_id, 'attempt_id': claim.attempt_id}}
    proof = {'authority': authority, 'overlay_catalog': catalog}
    handoff = SimpleNamespace(binding={'zip_sha256': digest})
    calls = []
    def read_authority(*args, restart=False):
        assert args[-3:] == ('key', 'request', authority)
        calls.append(restart)
        return authority, authority['applied']
    namespace = proof_functions({'control_readback', 'health'}, ROOT=tmp_path, SITE=site, json=json,
        sha=lambda raw: hashlib.sha256(raw).hexdigest(), assert_control_authority=read_authority)
    def readback(restart=False):
        return namespace['control_readback'](engine, 'readback_', paths, observer, request, 'key', handoff, proof,
                                             restart=restart)
    try:
        yield SimpleNamespace(readback=readback, resume=resume, request=request, calls=calls, paths=paths,
                              context=context, checks=checks, admission=admission,
                              write=lambda status: write_status(paths, status))
    finally:
        ingress.shutdown()
        ingress.server_close()
        engine.dispose()


@pytest.mark.parametrize('restart', [False, True])
def test_control_readback_accepts_actual_normal_and_resumed_public_projections(published_control, restart):
    control = published_control
    if restart:
        control.resume()
    status = json.loads(control.request('/status.json')[1])
    if restart:
        assert status['runtime_kind'] == 'normal'
        assert 'state' not in status['publication'] and 'terminal_outcome' not in status['publication']
    else:
        # spot17: a healthy normal producer has no such top-level wire keys.
        assert 'runtime_kind' not in status and 'reconciliation' not in status and 'local_receipt_bound' not in status
    _, read = control.readback(restart)
    assert read == status and control.calls == [restart]


COMMON_MUTATIONS = [
    (['mode'], 'recovery'), (['normal_ready'], False), (['normal_ready'], 1),
    (['runtime_state'], 'override'), (['locked_converged'], False),
    (['desired_revision'], 'foreign'), (['applied_revision'], 'foreign'),
    (['verified_running_revision'], 'foreign'), (['journal_phase'], 'recovery_succeeded'),
    (['publication', 'desired_revision_id'], 'foreign'),
    (['publication', 'verified_running_revision_id'], 'foreign'), (['publication', 'attempt_id'], 'foreign'),
]


@pytest.mark.parametrize('restart', [False, True])
@pytest.mark.parametrize('path,value', COMMON_MUTATIONS)
def test_control_readback_rejects_wrong_public_runtime_identity(published_control, restart, path, value):
    control = published_control
    if restart:
        control.resume()
    status = json.loads(control.request('/status.json')[1])
    target = status
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    control.write(status)
    with pytest.raises(AssertionError):
        control.readback(restart)


@pytest.mark.parametrize('path,value', [
    (['runtime_kind'], 'core-only'), (['desired_revision_id'], 'foreign'),
    (['verified_running_revision_id'], 'foreign'), (['attempt_id'], 'foreign'),
    (['reconciliation'], 'observed-maintenance'),
    (['local_receipt_bound'], False), (['local_attempt_id'], 'foreign'),
    (['local_applied_revision_id'], 'foreign'), (['publication', 'installation'], 'not-verified'),
    (['publication', 'reconciliation'], 'observed-maintenance'),
    (['publication', 'local_receipt_bound'], False), (['publication', 'local_attempt_id'], 'foreign'),
    (['publication', 'local_applied_revision_id'], 'foreign'),
])
def test_control_readback_rejects_wrong_resumption_binding(published_control, path, value):
    control = published_control
    control.resume()
    status = json.loads(control.request('/status.json')[1])
    target = status
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    control.write(status)
    with pytest.raises(AssertionError):
        control.readback(True)


@pytest.mark.parametrize('restart', [False, True])
def test_control_readback_rejects_missing_actual_public_identity_fields(published_control, restart):
    control = published_control
    if restart:
        control.resume()
    original = json.loads(control.request('/status.json')[1])
    paths = [path for path, _ in COMMON_MUTATIONS]
    paths += ([['runtime_kind'], ['desired_revision_id'], ['verified_running_revision_id'], ['attempt_id'],
               ['reconciliation'], ['local_receipt_bound'], ['local_attempt_id'], ['local_applied_revision_id'],
               ['publication', 'installation'], ['publication', 'reconciliation'], ['publication', 'local_receipt_bound'],
               ['publication', 'local_attempt_id'], ['publication', 'local_applied_revision_id']]
              if restart else [['publication', 'state'], ['publication', 'terminal_outcome'], ['publication', 'failure']])
    for path in paths:
        status = deepcopy(original)
        target = status
        for key in path[:-1]:
            target = target[key]
        del target[path[-1]]
        control.write(status)
        with pytest.raises((AssertionError, KeyError)):
            control.readback(restart)


@pytest.mark.parametrize('field,value', [('state', 'failed'), ('terminal_outcome', 'failed-stopped'),
                                        ('failure', {'stage': 'normal', 'reason': 'roles'})])
def test_control_readback_rejects_changed_normal_publication(published_control, field, value):
    control = published_control
    status = json.loads(control.request('/status.json')[1])
    status['publication'][field] = value
    control.write(status)
    with pytest.raises(AssertionError):
        control.readback()


@pytest.mark.parametrize('mode', ['recovery', 'maintenance', 'override'])
def test_control_readback_rejects_actual_non_normal_producer(published_control, mode):
    from docassemble_executor.journal import Recovery
    control = published_control
    if mode == 'override':
        control.context.journal.phase = 'override'
    else:
        control.context.journal.phase = 'recovery_succeeded'
        control.context.journal.recovery = Recovery(1, 'external failure', result='succeeded')
    controller._write_status(control.context, 'normal' if mode == 'override' else mode, role_checks=control.checks)
    status = json.loads(control.request('/status.json')[1])
    if mode != 'override':
        assert status['actual_recovery']['runtime_kind'] == 'core-only'
        assert status['verified_running_revision'] is None
    with pytest.raises(AssertionError):
        control.readback()


def test_control_readback_restart_requires_resumed_producer_not_old_normal_status(published_control):
    with pytest.raises(KeyError, match='runtime_kind'):
        published_control.readback(True)


def test_control_readback_refuses_admission_closure_despite_ready_stored_status(published_control):
    control = published_control
    assert controller.status(control.paths)['normal_ready'] is True
    control.admission.prepare()
    assert json.loads(control.request('/status.json')[1])['normal_ready'] is False
    with pytest.raises(AssertionError):
        control.readback()


@pytest.fixture
def resumed_control(authority, tmp_path, monkeypatch, request):
    from pathlib import Path
    import os
    import subprocess
    from docassemble.base.managed_json import json_response_payload
    from docassemble.base.managed_requests import ManagedRequests
    from docassemble_executor import alembic_probe, boot_observation, health, image_baseline, installation, inventory, published, rollback_schema, selected_baseline
    from docassemble_executor.config import load_config
    from docassemble_executor.alembic_probe import SchemaCheck
    from sqlalchemy import select

    assert authority.expected['hosts'] == []
    paths = authority.paths
    if getattr(request, 'param', None) == 'root-wrapper':
        assert os.geteuid() == 0  # Native root fixture; no monkeypatched UID evidence.
        import shutil
        uv = shutil.which('uv')
        if uv is None:
            pytest.skip('native pinned uv unavailable for actual root wrapper invocation')
        wrapper = tmp_path / 'uv-audit.sh'
        source = (ROOT / 'uv-experiment/fixture/uv-audit.sh').read_text()
        wrapper.write_text(source.replace('/var/log/docassemble-uv-invocations.log', str(authority.helper.AUDIT))
                          .replace('/usr/local/libexec/uv-pinned', uv))
        wrapper.chmod(0o700)
        paths = replace(paths, uv_binary=str(wrapper))
    journal = Journal.load(paths.journal_file)
    applied = AppliedState.load(paths.applied_file)
    context, checks = normal_control_context(paths, journal, applied)
    context.config = load_config(paths.config_file)
    observer = boot_observation.BootObservation.__new__(boot_observation.BootObservation)
    observer.engine, observer.tables, observer.prefix = authority.engine, authority.tables, 'proof_'
    observer._now = lambda _: datetime.now(UTC)
    def construct(installer, engine, authorize, prefix):
        installer.engine, installer.tables, installer.prefix = engine, authority.tables, prefix
    monkeypatch.setattr(installation.Installation, '__init__', construct)
    # Only external image, installed runtime, DB schema and service observations.
    monkeypatch.setattr(image_baseline, 'load_image_wheels', lambda *args: (authority.baseline, {}))
    monkeypatch.setattr(image_baseline, 'verify_image_recovery_core', lambda *args: None)
    monkeypatch.setattr(inventory, 'verify_environment', lambda *args: SimpleNamespace(ok=True))
    monkeypatch.setattr(alembic_probe, 'read_database_revision', lambda *args: 'native')
    monkeypatch.setattr(rollback_schema, 'check_schema', lambda *args: SchemaCheck('compatible', 'native schema', 'native'))
    monkeypatch.setattr(health, 'probe_runtime', lambda *args: health.ProbeResult(True))
    monkeypatch.setattr(controller, '_start_web', lambda *args, **kwargs: True)
    monkeypatch.setattr('docassemble_executor.roles.prepare_roles', lambda *args: checks)
    def forbidden(*args, **kwargs):
        pytest.fail('no-mutation boot dispatched claiming, apply, retry, setup or selection writes')
    for target, name in ((installation.Installation, 'claim_installation'),
                         (installation.InstallationPoller, 'run_once'),
                         (installation.InstallationPoller, '_recover_core'),
                         (installation, 'sync_frozen'), (controller, 'sync_frozen'),
                         (controller, 'apply_runtime'), (controller, 'run_recovery'),
                         (controller, '_create_tables'), (published, '_create_tables'), (published, 'prepare_published'),
                         (selected_baseline, 'retain_selection'), (selected_baseline, 'promote_recovery')):
        monkeypatch.setattr(target, name, forbidden)
    monkeypatch.setattr(installation.Installation, 'invalidate_normal', forbidden)
    calls = []
    real_run = subprocess.run
    def version(argv, **kwargs):
        assert argv == [paths.uv_binary, '--version'] and kwargs == {'capture_output': True, 'check': True}
        calls.append(argv)
        if getattr(request, 'param', None) == 'root-wrapper':
            return real_run(argv, **kwargs)
        # Process-boundary bytes are not kernel UID evidence; root-wrapper is.
        with authority.helper.AUDIT.open('ab') as audit:
            audit.write(b'0\t--version\n')
        return subprocess.CompletedProcess(argv, 0, b'uv 0.12.21\n')
    monkeypatch.setattr(installation.subprocess, 'run', version)
    admission = Admission(paths.state_dir)
    admission.open(consumers=True)
    ingress = start_ingress(0, 0, admission, lambda: controller.status(paths))
    def http(url, **kwargs):
        if url.startswith('/api/package_update_status'):
            return 200, json.dumps(json_response_payload(ManagedRequests(authority.service).status('1', authority.applied['request_id'], api=True)))
        try:
            response = urllib.request.urlopen('http://127.0.0.1:' + str(ingress.server_port) + url, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.code, response.read().decode()
    site = tmp_path / 'site'
    site.mkdir()
    catalog = {'docassemble-qualified26': {'slot': 'a' * 32, 'owner': '1', 'project': 'default',
                                          'name': 'docassemble-qualified26', 'import_name': 'docassemble.Qualified26'}}
    (site / 'active.json').write_text(json.dumps(catalog))
    proof = {'authority': deepcopy(authority.expected), 'overlay_catalog': catalog}
    handoff = SimpleNamespace(binding={'zip_sha256': authority.expected['original_zip_sha256']})
    namespace = proof_functions({'control_readback', 'health'}, ROOT=tmp_path, SITE=site, json=json,
        sha=authority.helper.sha, assert_control_authority=authority.helper.assert_control_authority)
    def readback(restart=False):
        return namespace['control_readback'](authority.engine, 'proof_', paths, authority.service, http, 'key', handoff,
                                             proof, restart=restart)
    def generations():
        with authority.engine.connect() as connection:
            return list(connection.execute(select(authority.tables['host_environment'].c.generation)).scalars())
    def reconcile():
        observation = observer.reconcile(proof['authority']['claim']['host_id'], journal, applied)
        assert generations() == [1]
        return observation
    def resume(observation):
        result = boot_observation.resume_published_boot(context, observer, observation, dict(observation, mode='maintenance'))
        assert result['normal_ready'] is True and result['reconciliation'] == 'resumed-normal'
        assert generations() == [2]
        return result
    try:
        yield SimpleNamespace(authority=authority, paths=paths, http=http, readback=readback,
                              reconcile=reconcile, resume=resume, calls=calls, proof=proof, site=site,
                              namespace=namespace, generations=generations,
                              context=context, observer=observer, checks=checks)
    finally:
        ingress.shutdown()
        ingress.server_close()


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('resumed_control', ['process-boundary', 'root-wrapper'], indirect=True)
def test_control_readback_real_report_terminal_empty_hosts_and_real_no_mutation_boot_gates(resumed_control):
    control = resumed_control
    immutable = json.dumps(control.proof, sort_keys=True)
    control.readback()
    observation = control.reconcile()
    with pytest.raises(AssertionError):
        control.readback(True)
    assert control.calls == []
    resumed = control.resume(observation)
    _, status = control.readback(True)
    assert all(status[key] == value for key, value in resumed.items())
    assert control.calls == [[control.paths.uv_binary, '--version']]
    fresh, _ = control.authority.helper.assert_control_authority(control.authority.engine, 'proof_', control.paths,
        control.authority.service, control.http, 'key', 'request', control.proof['authority'], restart=True)
    expected = control.proof['authority']
    assert fresh['managed_audit_sha256'] == control.authority.helper.sha(control.authority.helper.AUDIT.read_bytes())
    assert fresh['managed_audit_sha256'] != expected['managed_audit_sha256']
    assert fresh['claim']['runtime_generation'] == expected['claim']['runtime_generation'] == 2
    assert fresh['hosts'] == [{'id': expected['claim']['host_id'], 'generation': 2}]
    assert fresh['claim'] == expected['claim'] and fresh['receipt'] == expected['receipt']
    assert fresh['attempt_ids'] == expected['attempt_ids'] == ['attempt']
    assert json.dumps(control.proof, sort_keys=True) == immutable
    with pytest.raises(AssertionError):
        control.readback()
