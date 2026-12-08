"""Real SQLite selected graph and real private receipts, with independent mutations."""
import json
import os
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from docassemble.base.managed_json import json_response_payload
from docassemble.base.managed_preparation import Preparation, digest
from docassemble.base.managed_requests import ManagedRequests
from docassemble.base.managed_records import preparation_tables
from docassemble_executor.roles import INFRASTRUCTURE_ROLES, RUNTIME_ROLES
from playground_audit_fixture import make_worker_audit
from playground_overlay_fixture import ROOT
from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    Table,
    Text,
    create_engine,
    select,
    update,
)


def retained_boot_inputs(tmp_path, monkeypatch):
    """Real content-addressed bundle and qualified config; no solve/install needed."""
    from dataclasses import replace
    import zipfile
    import pwd
    import subprocess
    import sys
    from docassemble.base.managed_python import python_requires, python_target
    from docassemble_executor.bundles import sha256_file
    from docassemble_executor.paths import ExecutorPaths
    from docassemble_executor.registry_builder import UV_VERSION
    paths = replace(ExecutorPaths.from_env(), state_dir=tmp_path / 'state', run_dir=tmp_path / 'run',
        config_file=tmp_path / 'config.yml', status_file=tmp_path / 'status.json',
        journal_file=tmp_path / 'lifecycle', applied_file=tmp_path / 'applied')
    paths.state_dir.mkdir()
    paths.run_dir.mkdir()
    paths.config_file.write_text('allow updates: false\ndb:\n  table prefix: proof_\n')
    baseline = {'target': python_target(), 'tool': {'uv': UV_VERSION},
                'core': {'docassemble-base': {'version': '1'}},
                'image_baseline': {'digest': 'b' * 64}, 'config': {'index_url': 'https://pypi.org/simple'}}
    descriptor = tmp_path / 'baseline.json'
    descriptor.write_text(json.dumps({'format': 1, 'baseline': baseline}))
    staging = tmp_path / 'staging'
    staging.mkdir()
    (staging / 'pyproject.toml').write_text(f'[project]\nname="retained"\nversion="1"\nrequires-python="{python_requires()}"\n')
    (staging / 'uv.lock').write_text(f'version=1\nrequires-python="{python_requires()}"\n')
    inventory = {'docassemble-scratch26': {'version': '1'}}
    (staging / 'inventory.json').write_text(json.dumps(inventory))
    (staging / 'installed-material.json').write_text('{}')
    (staging / 'tool.json').write_text(json.dumps({'uv': UV_VERSION, 'target': python_target()}))
    (staging / 'wheels').mkdir()
    with zipfile.ZipFile(staging / 'wheels/docassemble_webapp-1-py3-none-any.whl', 'w') as wheel:
        wheel.writestr('docassemble_webapp-1.dist-info/METADATA', 'Name: docassemble.webapp\nVersion: 1\n')
        wheel.writestr('docassemble/webapp/alembic/versions/native.py', "revision = 'native'\n")
    manifest = {p.relative_to(staging).as_posix(): sha256_file(p) for p in staging.rglob('*') if p.is_file()}
    (staging / 'manifest.json').write_text(json.dumps(manifest))
    store = tmp_path / 'store'
    store.mkdir()
    bundle_digest = digest(manifest)
    # RegistryBuilder's retained output is owned by the irreversible nonroot
    # preparation worker, not by proof root. Preserve that topology in live tests.
    account = pwd.getpwnam('nobody')
    for parent in [tmp_path, *tmp_path.parents]:
        if str(parent).startswith('/tmp/'):
            parent.chmod(0o755)
    store.chmod(0o777)
    monkeypatch.setenv('DA_ENVIRONMENT_USER', account.pw_name)
    child = subprocess.Popen([sys.executable, '-B', '-c',
        'import os,sys,shutil;from pathlib import Path;'
        'os.setgroups([]);os.setgid(int(sys.argv[3]));os.setuid(int(sys.argv[4]));'
        'source,destination=map(Path,sys.argv[1:3]);'
        'shutil.copytree(source,destination);destination.chmod(0o700);'
        '[(path.chmod(0o700 if path.is_dir() else 0o600)) for path in destination.rglob("*")]',
        str(staging), str(store / bundle_digest), str(account.pw_gid), str(account.pw_uid)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert child.wait(timeout=10) == 0, 'worker retained fixture creation refused'
    assert (store / bundle_digest).stat().st_uid == account.pw_uid
    for name, value in {'DA_UV_MANAGED': 'true', 'DA_DURABLE_WORK_STORE': str(store),
                        'DA_QUALIFIED_IMAGE_BASELINE': str(descriptor), 'CONTAINERROLE': 'all'}.items():
        monkeypatch.setenv(name, value)
    return paths, baseline, {'digest': bundle_digest, 'inventory': inventory, 'artifacts': {},
                            'project_digest': manifest['pyproject.toml'], 'lock_digest': manifest['uv.lock']}


@pytest.fixture
def authority(tmp_path, monkeypatch, request):
    if os.geteuid() != 0:
        pytest.skip('real root lifecycle receipt ownership requires native root run')
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_authority as helper
    metadata = MetaData()
    tables = preparation_tables('proof_', metadata)
    package = Table('proof_package', metadata, Column('id', Integer, primary_key=True), Column('name', Text))
    auth = Table('proof_package_auth', metadata, Column('id', Integer, primary_key=True), Column('owner', Text))
    engine = create_engine('sqlite://')
    metadata.create_all(engine)
    archive = tmp_path / 'Scratch26.zip'
    archive.write_bytes(b'original generated ZIP stand-in')
    artifact = {'normalized_name': 'docassemble-scratch26', 'digest': __import__('hashlib').sha256(archive.read_bytes()).hexdigest()}
    inputs = {'artifact': artifact, 'ownership_effects': {'owner_id': '1'}, 'material_stores': {'artifact': '/private/path'},
              'requirement': {'declaration': 'docassemble-scratch26'}, 'contributions': []}
    variant = getattr(request, 'param', None)
    boot = variant in ('boot-gates', 'api-boot-gates')
    request_id = '00000000-0000-0000-0000-000000000026' if variant == 'api-boot-gates' else 'request'
    if boot:
        paths, baseline, bundle = retained_boot_inputs(tmp_path, monkeypatch)
        inputs['baseline'] = baseline
        inputs['requirement']['normalized_name'] = 'docassemble-scratch26'
    else:
        bundle = {'digest': 'd' * 64, 'inventory': {'docassemble-scratch26': {'version': '1'}}, 'artifacts': {}}
    result = {'bundle': bundle}
    result_digest = digest({'inputs': inputs, 'result': result})
    context = {'request_id': request_id, 'actor_id': '1', 'operation': 'add', 'kind': 'routine',
               'key': '26-independent-management', 'request_digest': 'input-digest', 'candidate_id': 'candidate',
               'restart': True, 'inputs_digest': digest({key: value for key, value in inputs.items() if key != 'material_stores'})}
    claim = {'attempt_id': 'attempt', 'revision_id': 'revision', 'fence': 1, 'host_id': '00000000-0000-0000-0000-000000000001' if boot else 'host',
             'runtime_generation': 2, 'bundle_digest': bundle['digest'], 'target': {'python': '3.14'}}
    receipt = {'identity': claim, 'outcome': 'applied-normal', 'normal_verified': True, 'child_safe': True,
               'mutation_started': True, 'failure': None, 'inventory': {'docassemble-scratch26': '1'},
               'readiness': {'schema_verified': True, 'roles': sorted(RUNTIME_ROLES + INFRASTRUCTURE_ROLES)}}
    operation = {'id': 'attempt', 'kind': 'published-apply', 'revision': 'revision', 'binding': claim, 'started_at': 'original'}
    if not boot:
        paths = SimpleNamespace(journal_file=tmp_path / 'lifecycle', applied_file=tmp_path / 'applied')
    else:
        (paths.state_dir / 'installation-host.json').write_text(json.dumps({'id': claim['host_id']}))
    journal = {'phase': 'verified', 'verified_revision': 'revision', 'attempt_result': receipt, 'operation': operation}
    paths.journal_file.write_text(json.dumps(journal))
    paths.applied_file.write_text(json.dumps({'revision': 'revision', 'core_baseline': 'original-core'}))
    for path in (paths.journal_file, paths.applied_file):
        path.chmod(0o600)
    audit = make_worker_audit(request)
    monkeypatch.setattr(helper, 'AUDIT', audit)
    now = datetime.now(UTC)
    snapshot = {'target': claim['target'], 'schema_mode': 'unchanged',
                'image_baseline': {'digest': 'b' * 64}, 'core': {'bundle': 'external-core'},
                'publication': {'approver_id': '1', 'result_digest': result_digest, 'inputs': inputs, 'result': result}}
    if boot:
        snapshot.update({key: baseline[key] for key in ('target', 'tool', 'core', 'image_baseline')})
        snapshot['recovery_baseline'] = {key: baseline[key] for key in ('image_baseline', 'core')}
    with engine.begin() as connection:
        connection.execute(tables['revision'].insert(), {'id': 'revision', 'snapshot': snapshot})
        connection.execute(tables['installation_attempt'].insert(), {'id': 'attempt', 'revision_id': 'revision',
            'record': {'actor_id': '1', 'phase': 'running', 'fence': 1, 'claim': claim}})
        connection.execute(tables['candidate'].insert(), {'id': 'candidate', 'requester_id': '1', 'operation': 'add',
            'request_digest': 'input-digest', 'publication_generation': 1, 'input_generation': 1, 'target_generation': 1,
            'runtime_generation': 1, 'inputs': inputs, 'state': 'published', 'fence': 1, 'result': result,
            'result_digest': result_digest, 'ready_at': now, 'expires_at': now})
        connection.execute(tables['change_request'].insert(), {'id': request_id, 'actor_id': '1', 'operation': 'add', 'kind': 'routine',
            'key': context['key'], 'request_digest': 'input-digest', 'candidate_id': 'candidate',
            'authority_binding': {'context': context, 'signature': 'SECRET'}, 'state': 'applied', 'result_digest': result_digest,
            'publication_key': 'routine:' + request_id, 'revision_id': 'revision', 'attempt_id': 'attempt', 'fence': 1,
            'outcome': 'applied-normal', 'created_at': now, 'updated_at': now})
        connection.execute(tables['publication_result'].insert(), {'actor_id': '1', 'key': 'routine:' + request_id,
            'request_digest': digest({'candidate_id': 'candidate', 'result_digest': result_digest}),
            'candidate_id': 'candidate', 'revision_id': 'revision', 'attempt_id': 'attempt'})
        connection.execute(tables['environment_state'].insert(), {'id': 1, 'managed': True, 'desired_revision_id': 'revision',
            'active_attempt_id': 'attempt', 'publication_generation': 1, 'input_generation': 1, 'target_generation': 1,
            'runtime_generation': claim['runtime_generation'], 'snapshot': {'runtime': {'kind': 'unknown', 'inventory': {}}}})
        if not boot:
            connection.execute(tables['host_environment'].insert(), {'id': 'host', 'generation': 2, 'observation': {}})
        connection.execute(tables['package_identity'].insert(), {'id': 'identity', 'normalized_name': 'docassemble-scratch26',
            'display_name': 'Scratch26', 'owner_id': '1'})
        connection.execute(tables['requirement_contribution'].insert(), {'id': 'contribution', 'identity_id': 'identity',
            'origin': 'interactive', 'declaration': 'docassemble-scratch26', 'active': True})
        connection.execute(package.insert(), {'id': 1, 'name': 'Scratch26'})
        connection.execute(auth.insert(), {'id': 1, 'owner': '1'})
    # Only substitute the PostgreSQL construction boundary and authorizer. All
    # selected rows, publication_status, candidate status and envelope are real.
    service = Preparation.__new__(Preparation)
    service.engine, service.tables, service.prefix = engine, tables, 'proof_'
    service.authorize = lambda connection, actor, operation, candidate: actor == '1' and operation == 'status'
    from docassemble_executor.installation import Installation
    installer = Installation.__new__(Installation)
    installer.engine, installer.tables, installer.prefix = engine, tables, 'proof_'
    assert installer.report_terminal(receipt) == 'reported'
    applied = json_response_payload(ManagedRequests(service).status('1', request_id, api=True))
    assert applied['attempt_phase'] == 'reported-terminal'
    request = lambda *args, **kwargs: (200, json.dumps(applied))
    expected, _ = helper.assert_control_authority(engine, 'proof_', paths, service, request, 'SECRET', request_id)
    assert 'SECRET' not in json.dumps(expected) and '/private/path' not in json.dumps(expected)
    yield SimpleNamespace(helper=helper, engine=engine, tables=tables, service=service, paths=paths,
                          request=request, applied=applied, expected=expected, journal=journal, package=package, auth=auth,
                          snapshot=snapshot, baseline=baseline if boot else None)
    engine.dispose()


def check(fixture, *, restart=False):
    return fixture.helper.assert_control_authority(fixture.engine, 'proof_', fixture.paths, fixture.service,
        fixture.request, 'SECRET', 'request', fixture.expected, restart=restart)


def mutate(fixture, table, path, value):
    relation = fixture.tables[table]
    with fixture.engine.begin() as connection:
        row = dict(connection.execute(select(relation)).mappings().one())
        changed = deepcopy(row[path[0]])
        target = changed
        for key in path[1:-1]:
            target = target[key]
        if len(path) == 1:
            changed = value
        else:
            target[path[-1]] = value
        connection.execute(update(relation).values(**{path[0]: changed}))


@pytest.mark.parametrize('table,path,value', [
    ('change_request', ['actor_id'], 'other'), ('candidate', ['requester_id'], 'other'),
    ('revision', ['snapshot', 'publication', 'approver_id'], 'other'), ('installation_attempt', ['record', 'actor_id'], 'other'),
    ('change_request', ['candidate_id'], 'foreign'), ('change_request', ['result_digest'], 'foreign'),
    ('change_request', ['publication_key'], 'foreign'), ('publication_result', ['request_digest'], 'input-digest'),
    ('publication_result', ['candidate_id'], 'foreign'), ('publication_result', ['revision_id'], 'foreign'),
    ('publication_result', ['attempt_id'], 'foreign'), ('publication_result', ['actor_id'], 'other'),
    ('candidate', ['result_digest'], 'foreign'), ('candidate', ['state'], 'ready'),
    ('change_request', ['request_digest'], 'foreign'), ('change_request', ['outcome'], 'failed-stopped'),
    ('change_request', ['authority_binding', 'context', 'inputs_digest'], 'foreign'),
    ('installation_attempt', ['record', 'claim', 'host_id'], 'foreign'),
    ('installation_attempt', ['record', 'terminal', 'identity', 'attempt_id'], 'foreign'),
    ('installation_attempt', ['record', 'terminal', 'child_safe'], False),
    ('installation_attempt', ['record', 'terminal', 'normal_verified'], False),
    ('installation_attempt', ['record', 'terminal', 'outcome'], 'failed-stopped'),
    ('environment_state', ['active_attempt_id'], 'attempt'), ('environment_state', ['desired_revision_id'], 'foreign'),
    ('environment_state', ['snapshot', 'runtime', 'attempt_id'], 'foreign'),
    ('environment_state', ['runtime_generation'], 4), ('host_environment', ['generation'], 3),
    ('environment_state', ['snapshot', 'stable_field'], 'foreign'),
    ('package_identity', ['owner_id'], 'other'), ('requirement_contribution', ['active'], False),
])
@pytest.mark.parametrize('restart', [False, True])
def test_control_authority_live_graph_rejects_changed_fields_with_healthy_applied_http(authority, table, path, value, restart):
    if restart:
        prepare_restart(authority)
        if table == 'environment_state' and path == ['runtime_generation']:
            value = authority.expected['environment']['runtime_generation']
        elif table == 'host_environment':
            value = 1
    check(authority, restart=restart)
    mutate(authority, table, path, value)
    with pytest.raises((AssertionError, KeyError)):
        check(authority, restart=restart)


@pytest.mark.parametrize('target', ['journal-binding', 'journal-receipt', 'journal-revision', 'journal-schema', 'local-applied', 'local-core', 'audit', 'package', 'package-auth', 'attempt-set'])
@pytest.mark.parametrize('restart', [False, True])
def test_control_authority_receipt_audit_and_ownership_cannot_be_replaced_by_http(authority, target, restart):
    if restart:
        prepare_restart(authority)
    check(authority, restart=restart)
    if target.startswith('journal'):
        changed = deepcopy(authority.journal)
        if target == 'journal-binding':
            changed['operation']['binding']['host_id'] = 'foreign'
        elif target == 'journal-receipt':
            changed['attempt_result']['identity']['attempt_id'] = 'foreign'
        elif target == 'journal-schema':
            changed['schema'] = {'identity': 'foreign'}
        else:
            changed['verified_revision'] = 'foreign'
        authority.paths.journal_file.write_text(json.dumps(changed))
    elif target == 'local-applied':
        authority.paths.applied_file.write_text('{"revision":"foreign"}')
    elif target == 'local-core':
        authority.paths.applied_file.write_text('{"revision":"revision","core_baseline":"foreign"}')
    elif target == 'audit':
        authority.helper.AUDIT.write_text('another install')
    else:
        with authority.engine.begin() as connection:
            if target == 'attempt-set':
                connection.execute(authority.tables['installation_attempt'].insert(), {'id': 'extra', 'revision_id': 'revision', 'record': {}})
            else:
                connection.execute(update(authority.package if target == 'package' else authority.auth).values(
                    **({'name': 'foreign'} if target == 'package' else {'owner': 'other'})))
    with pytest.raises(AssertionError):
        check(authority, restart=restart)


@pytest.mark.parametrize('field', ['request_id', 'candidate_id', 'result_digest', 'attempt_id', 'revision_id', 'publication',
                                 'failure', 'approval_supported', 'state', 'terminal_outcome', 'candidate_state',
                                 'attempt_phase', 'desired_revision_id', 'verified_running_revision_id'])
def test_control_authority_authenticated_status_is_fresh_and_exact(authority, field):
    authority.applied[field] = True if field == 'approval_supported' else 'foreign'
    with pytest.raises(AssertionError):
        check(authority)


def test_control_authority_accepts_producer_terminal_http_but_retains_sql_succeeded(authority):
    current, applied = check(authority)
    assert current == authority.expected and applied == authority.applied
    with authority.engine.connect() as connection:
        record = connection.scalar(select(authority.tables['installation_attempt'].c.record))
    assert record['phase'] == 'succeeded' and applied['attempt_phase'] == 'reported-terminal'


def test_control_authority_rejects_sql_only_succeeded_phase_on_http(authority):
    authority.applied['attempt_phase'] = 'succeeded'
    with pytest.raises(AssertionError):
        check(authority)


def test_control_authority_rejects_http_only_terminal_phase_in_sql(authority):
    mutate(authority, 'installation_attempt', ['record', 'phase'], 'reported-terminal')
    with pytest.raises(AssertionError):
        check(authority)


def test_control_authority_restart_permits_only_legitimate_generation_observations(authority):
    from docassemble_executor.boot_observation import BootObservation
    from docassemble_executor.journal import Journal
    from docassemble_executor.state import AppliedState
    observer = BootObservation.__new__(BootObservation)
    observer.engine, observer.tables, observer.prefix = authority.engine, authority.tables, 'proof_'
    observer._now = lambda _: datetime.now(UTC)
    journal, applied = Journal.load(authority.paths.journal_file), AppliedState.load(authority.paths.applied_file)
    observation = observer.reconcile('host', journal, applied)
    with pytest.raises(AssertionError):
        check(authority, restart=True)  # Process loss is not normal readiness.
    snapshot = observer.resumable(observation, journal, applied)
    assert snapshot is not None
    resumed = observer.record_resumed('host', observation, journal.attempt_result, snapshot)
    assert resumed['local_receipt_bound'] is True and resumed['reconciliation'] == 'resumed-normal'
    with pytest.raises(AssertionError):
        check(authority)
    with authority.helper.AUDIT.open('ab') as audit:
        audit.write(b'0\t--version\n')
    check(authority, restart=True)
    mutate(authority, 'environment_state', ['input_generation'], 2)
    with pytest.raises(AssertionError):
        check(authority, restart=True)


@pytest.mark.parametrize('table,path,value', [
    ('installation_attempt', ['record', 'terminal', 'identity', 'host_id'], 'foreign'),
    ('revision', ['snapshot', 'publication', 'result', 'bundle', 'digest'], 'f' * 64),
    ('installation_attempt', ['record', 'actor_id'], 'other'),
])
def test_control_authority_restart_still_rejects_receipt_bundle_and_actor_changes(authority, table, path, value):
    prepare_restart(authority)
    mutate(authority, table, path, value)
    with pytest.raises(AssertionError):
        check(authority, restart=True)


def test_control_authority_read_transaction_has_no_mutating_sql_and_bounded_sets(authority, monkeypatch):
    from sqlalchemy import event
    statements = []
    event.listen(authority.engine, 'before_cursor_execute', lambda conn, cursor, statement, *args: statements.append(statement))
    check(authority)
    assert statements and all(statement.lstrip().upper().startswith('SELECT') for statement in statements)
    monkeypatch.setattr(authority.helper, 'MAX_ROWS', 0)
    with pytest.raises(AssertionError, match='bound'):
        check(authority)


def prepare_restart(authority):
    mutate(authority, 'environment_state', ['runtime_generation'], 5)
    mutate(authority, 'host_environment', ['generation'], 4)
    with authority.helper.AUDIT.open('ab') as audit:
        audit.write(b'0\t--version\n')


@pytest.mark.parametrize('raw', [
    b'prefix', b'prefix0\t--version\n0\t--version\n', b'changed0\t--version\n', b'pref0\t--version\n',
    b'prefix33\t--version\n', b'prefix999\t--version\n', b'prefix0\t--version extra\n',
    b'prefix0\t--version\r\n', b'prefix0\t--version', b'prefix0\t--version\ntrailing',
    *[b'prefix0\t' + command + b'\n0\t--version\n' for command in
      (b'sync --frozen', b'lock', b'build', b'pip install', b'pip install --target /tmp/site', b'other')],
    *[b'prefix0\t--version\n0\t' + command + b'\n' for command in (b'sync', b'lock', b'build', b'pip install')],
])
def test_control_audit_restart_refuses_anything_except_exact_authenticated_prefix_and_one_version(tmp_path, monkeypatch, raw):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_authority as helper
    audit = tmp_path / 'audit'
    audit.write_bytes(raw)
    monkeypatch.setattr(helper, 'AUDIT', audit)
    # Pure wrapper semantics; real owner/path refusal is covered separately.
    monkeypatch.setattr(helper, 'read_audit', lambda path: path.read_bytes())
    with pytest.raises(AssertionError):
        helper.assert_control_audit(helper.sha(b'prefix'), restart=True)


def test_control_audit_reads_raw_bytes_once_and_returns_truthful_digest(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_authority as helper
    prefix = b'non-UTF8\xff\r\n999\tsync --frozen\n'
    raw = prefix + b'0\t--version\n'
    audit = tmp_path / 'audit'
    audit.write_bytes(raw)
    reads = []
    def read_bytes():
        reads.append(audit.read_bytes())
        audit.write_bytes(raw + b'0\t--version\n')
        return reads[-1]
    monkeypatch.setattr(helper, 'AUDIT', audit)
    # The wrapper consumes one captured snapshot, not Path.read_bytes directly.
    # Descriptor policy and in-span mutation refusals have real-worker tests.
    monkeypatch.setattr(helper, 'read_audit', lambda path: path.read_bytes())
    with monkeypatch.context() as capture:
        capture.setattr(helper, 'read_audit', lambda path: read_bytes())
        assert helper.assert_control_audit(helper.sha(prefix), restart=True) == helper.sha(raw)
    assert reads == [raw]
    audit.write_bytes(raw)
    with pytest.raises(AssertionError):
        helper.assert_control_audit(helper.sha(prefix))
    with pytest.raises(AssertionError):
        helper.assert_control_audit(restart=True)
    audit.write_bytes(prefix)
    assert helper.assert_control_audit(helper.sha(prefix)) == helper.sha(prefix)


@pytest.mark.parametrize('previous,current', [
    ([], [('host', 2)]),
    ([('z', 7)], [('host', 2), ('z', 8)]),
    ([('host', 2), ('z', 7)], [('z', 7), ('host', 4)]),
    ([], []), ([], [('host', 1)]), ([], [('host', 3)]), ([], [('other', 2)]),
    ([], [('host', 2), ('other', 2)]),
    ([('z', 7)], [('host', 2)]), ([('z', 7)], [('host', 2), ('other', 7)]),
    ([('z', 7)], [('host', 2), ('z', 6)]),
    ([('host', 2)], [('host', 1)]), ([('host', 2)], [('host', 3), ('other', 2)]),
])
def test_control_authority_restart_hosts_are_id_keyed_claim_only_and_generations_bounded(authority, previous, current):
    relation = authority.tables['host_environment']
    def hosts(rows):
        with authority.engine.begin() as connection:
            connection.execute(relation.delete())
            if rows:
                connection.execute(relation.insert(), [{'id': host, 'generation': generation, 'observation': {}}
                                                       for host, generation in rows])
    hosts(previous)
    authority.expected, _ = authority.helper.assert_control_authority(authority.engine, 'proof_', authority.paths,
        authority.service, authority.request, 'SECRET', 'request')
    immutable = deepcopy(authority.expected)
    mutate(authority, 'environment_state', ['runtime_generation'], 5)
    with authority.helper.AUDIT.open('ab') as audit:
        audit.write(b'0\t--version\n')
    hosts(current)
    if (previous, current) in [([], [('host', 2)]), ([('z', 7)], [('host', 2), ('z', 8)]),
                              ([('host', 2), ('z', 7)], [('z', 7), ('host', 4)])]:
        fresh, _ = check(authority, restart=True)
        assert fresh['managed_audit_sha256'] == authority.helper.sha(authority.helper.AUDIT.read_bytes())
        assert fresh['managed_audit_sha256'] != authority.expected['managed_audit_sha256']
    else:
        with pytest.raises(AssertionError, match='host'):
            check(authority, restart=True)
    assert authority.expected == immutable
