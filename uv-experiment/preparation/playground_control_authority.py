"""Read-only terminal graph checks for the Playground proof's one command cut."""
import json
from pathlib import Path

from docassemble.base.managed_json import json_response_payload
from docassemble.base.managed_preparation import digest
from playground_control_audit import read_audit
from playground_control_handoff import MAX_BYTES, canonical, private_read, sha
from sqlalchemy import create_engine, select, text
from sqlalchemy.pool import NullPool

IDENTITIES = ('request_id', 'candidate_id', 'result_digest', 'attempt_id', 'revision_id')
GENERATIONS = ('publication_generation', 'input_generation', 'target_generation', 'runtime_generation')
MAX_ROWS = 4096
AUDIT = Path('/var/log/docassemble-uv-invocations.log')


def _rows(connection, query):
    rows = [dict(row) for row in connection.execute(query.limit(MAX_ROWS + 1)).mappings()]
    assert len(rows) <= MAX_ROWS, 'control authority row bound exceeded'
    return rows


def read_control_capture(engine, prefix, service, request_id, *, timeout_ms=None):
    """One read-only SQL cut; full host observations are supplemental, not authority."""
    if timeout_ms is not None:
        assert type(timeout_ms) is int and 0 < timeout_ms <= 5000
    if timeout_ms is not None and engine.dialect.name == 'postgresql' and timeout_ms < 1000:
        raise TimeoutError('control SQL connection budget exhausted')
    connect_timeout = 5 if timeout_ms is None else max(1, timeout_ms // 1000)
    reader = (create_engine(engine.url, connect_args={'connect_timeout': connect_timeout}, poolclass=NullPool)
              if engine.dialect.name == 'postgresql' else engine)
    try:
        with reader.connect() as connection, connection.begin():
            if reader.dialect.name == 'postgresql':
                connection.execute(text('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY'))
                statement_ms = 10000 if timeout_ms is None else timeout_ms
                lock_ms = 5000 if timeout_ms is None else timeout_ms
                connection.execute(text("SET LOCAL statement_timeout = '" + str(statement_ms) + "ms'"))
                connection.execute(text("SET LOCAL lock_timeout = '" + str(lock_ms) + "ms'"))
            tables = service.tables
            def one(name, identity):
                rows = _rows(connection, select(tables[name]).where(tables[name].c.id == identity))
                assert len(rows) == 1, 'control authority named row missing'
                return rows[0]
            change = one('change_request', request_id)
            candidate = one('candidate', change['candidate_id'])
            revision = one('revision', change['revision_id'])
            attempt = one('installation_attempt', change['attempt_id'])
            records = tables['publication_result']
            publication = _rows(connection, select(records).where(
                records.c.actor_id == change['actor_id'], records.c.key == change['publication_key']))
            assert len(publication) == 1, 'control authority publication missing'
            environment = one('environment_state', 1)
            attempts = _rows(connection, select(tables['installation_attempt'].c.id).order_by(tables['installation_attempt'].c.id))
            host_observations = _rows(connection, select(tables['host_environment']).order_by(tables['host_environment'].c.id))
            assert len(canonical(json_response_payload(host_observations))) <= MAX_BYTES, 'control host observations exceed bound'
            hosts = [{key: row[key] for key in ('id', 'generation')} for row in host_observations]
            ownership = {}
            for name in ('package_identity', 'requirement_contribution'):
                ownership[name] = sha(canonical(_rows(connection, select(tables[name]).order_by(tables[name].c.id))))
            # Store digests, not Package URLs, user records or credential bindings.
            for name in ('package', 'package_auth'):
                rows = list(connection.execute(text('SELECT * FROM ' + prefix + name + ' ORDER BY id LIMIT 4097')).mappings())
                assert len(rows) <= MAX_ROWS, 'control ownership row bound exceeded'
                ownership[name] = digest(json_response_payload([dict(row) for row in rows]))
            graph = {'change': change, 'candidate': candidate, 'revision': revision, 'attempt': attempt,
                     'publication': publication[0], 'environment': environment,
                     'attempt_ids': [row['id'] for row in attempts], 'hosts': hosts, 'ownership': ownership}
            return graph, host_observations
    finally:
        if reader is not engine:
            reader.dispose()


def read_control_graph(engine, prefix, service, request_id):
    """Compatibility live reader: retain the original graph and host-pair shape."""
    return read_control_capture(engine, prefix, service, request_id)[0]


def validate_control_audit(raw, expected=None, *, restart=False):
    """Authenticate these exact captured bytes, without another filesystem read."""
    assert isinstance(raw, bytes) and len(raw) <= MAX_BYTES, 'control audit exceeds bound'
    if restart:
        suffix = b'0\t--version\n'
        assert expected is not None and raw.endswith(suffix), 'control restart audit observation missing'
        assert sha(raw[:-len(suffix)]) == expected, 'control restart audit prefix changed'
    elif expected is not None:
        assert sha(raw) == expected, 'control managed audit changed'
    return sha(raw)


def assert_control_audit(expected=None, *, restart=False):
    """Live compatibility wrapper; return the digest of the one raw read."""
    return validate_control_audit(read_audit(AUDIT), expected, restart=restart)


def captured_json(raw):
    """Bounded product JSON: permit its formatting, not duplicate/nonfinite fields."""
    assert isinstance(raw, bytes) and len(raw) <= MAX_BYTES, 'control input exceeds bound'
    def pairs(items):
        result = {}
        for key, value in items:
            assert key not in result, 'duplicate control input field'
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=pairs,
                       parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite control input')))
    assert isinstance(value, dict)
    canonical(value)  # Reject exponent overflow/nested nonfinite values, not product formatting.
    return value


def validate_captured_control_graph(graph, identities, *, journal_raw, applied_raw, audit_raw,
                                    expected_audit=None, restart=False):
    """Original semantic authority, derived only from the supplied SQL/local cut."""
    assert set(graph) == {'change', 'candidate', 'revision', 'attempt', 'publication', 'environment', 'attempt_ids', 'hosts', 'ownership'}
    assert len(canonical(json_response_payload(graph))) <= MAX_BYTES, 'control graph exceeds bound'
    assert len(graph['attempt_ids']) <= MAX_ROWS and len(graph['hosts']) <= MAX_ROWS
    assert all(set(row) == {'id', 'generation'} for row in graph['hosts']), 'supplemental hosts entered original authority'
    change, candidate, revision, attempt, publication, environment = (
        graph[name] for name in ('change', 'candidate', 'revision', 'attempt', 'publication', 'environment'))
    snapshot = revision['snapshot']
    published = snapshot['publication']
    result, claim, receipt = candidate['result'], attempt['record']['claim'], attempt['record']['terminal']
    assert change['id'] == identities['request_id'] and candidate['id'] == change['candidate_id'] == identities['candidate_id']
    assert change['revision_id'] == revision['id'] == attempt['revision_id'] == identities['revision_id']
    assert change['attempt_id'] == attempt['id'] == identities['attempt_id']
    assert change['actor_id'] == candidate['requester_id'] == published['approver_id'] == attempt['record']['actor_id'] == publication['actor_id'] == '1'
    assert change['operation'] == candidate['operation'] == 'add' and change['kind'] == 'routine'
    assert change['key'] == '26-independent-management' and change['publication_key'] == 'routine:' + change['id']
    assert change['state'] == 'applied' and change['outcome'] == 'applied-normal' and change['failure'] is None
    assert candidate['state'] == 'published' and candidate['request_digest'] == change['request_digest']
    artifact = candidate['inputs']['artifact']
    assert artifact['normalized_name'] == 'docassemble-scratch26'
    assert len(artifact['digest']) == 64
    assert change['result_digest'] == candidate['result_digest'] == published['result_digest'] == identities['result_digest']
    assert candidate['result_digest'] == digest({'inputs': candidate['inputs'], 'result': result})
    assert published['inputs'] == candidate['inputs'] and published['result'] == result
    context = change['authority_binding']['context']
    for key in ('actor_id', 'operation', 'kind', 'key', 'request_digest', 'candidate_id'):
        assert context[key] == change[key], 'control request input binding changed'
    assert context['request_id'] == change['id'] and context['restart'] is True
    assert context['inputs_digest'] == digest({k: v for k, v in candidate['inputs'].items() if k != 'material_stores'})
    assert publication['key'] == change['publication_key']
    for key in ('candidate_id', 'revision_id', 'attempt_id'):
        assert publication[key] == change[key]
    assert publication['request_digest'] == digest({'candidate_id': candidate['id'], 'result_digest': candidate['result_digest']})
    assert attempt['record']['phase'] == 'succeeded'
    assert receipt['outcome'] == 'applied-normal' and receipt['normal_verified'] is True and receipt['child_safe'] is True
    assert receipt['mutation_started'] is True and receipt['failure'] is None
    assert receipt['identity'] == claim and claim['attempt_id'] == attempt['id'] and claim['revision_id'] == revision['id']
    assert claim['fence'] == attempt['record']['fence'] and claim['target'] == snapshot['target']
    assert claim['bundle_digest'] == result['bundle']['digest']
    from docassemble_executor.roles import INFRASTRUCTURE_ROLES, RUNTIME_ROLES
    assert receipt['readiness'] == {'schema_verified': True, 'roles': sorted(RUNTIME_ROLES + INFRASTRUCTURE_ROLES)}
    assert receipt['inventory'] == {name: row['version'] for name, row in result['bundle']['inventory'].items()}
    journal = captured_json(journal_raw)
    local_applied = captured_json(applied_raw)
    assert journal['phase'] == 'verified' and journal['verified_revision'] == revision['id']
    assert journal['attempt_result'] == receipt
    operation = journal['operation']
    assert operation['kind'] == 'published-apply' and operation['id'] == attempt['id'] and operation['revision'] == revision['id']
    assert operation['binding'] == claim and local_applied['revision'] == revision['id']
    if snapshot.get('schema_mode') != 'unchanged':
        schema = journal['schema']
        assert schema['result'] == 'succeeded' and schema['attempt_id'] == attempt['id'] and schema['revision'] == revision['id']
    assert environment['managed'] is True and environment['desired_revision_id'] == revision['id'] and environment['active_attempt_id'] is None
    runtime = environment['snapshot']['runtime']
    assert runtime == {'kind': 'normal', 'inventory': result['bundle']['inventory'], 'revision_id': revision['id'], 'attempt_id': attempt['id']}
    # Full selected immutable records are hashed, rather than retaining credentials
    # or a signed continuation authorization in the root proof handoff.
    stable = {
        'applied': {key: identities[key] for key in IDENTITIES}, 'original_zip_sha256': artifact['digest'],
        'request_sha256': digest(json_response_payload(dict(change))), 'candidate_sha256': digest(json_response_payload(dict(candidate))),
        'revision_sha256': digest(dict(revision)), 'attempt_sha256': digest(dict(attempt)),
        'publication': publication, 'published_bundle': result['bundle'],
        'claim': claim, 'receipt': receipt, 'journal_operation': operation,
        'journal_receipt_sha256': sha(canonical(journal['attempt_result'])),
        'journal_schema_sha256': digest({key: journal.get(key) for key in ('schema', 'schema_release', 'clearance')}),
        'local_applied': {key: local_applied[key] for key in ('revision', 'core_baseline')},
        'attempt_ids': graph['attempt_ids'], 'ownership': graph['ownership'],
        'environment': {key: environment[key] for key in ('id', 'managed', 'desired_revision_id', 'active_attempt_id', *GENERATIONS)},
        'environment_full_snapshot_sha256': digest(environment['snapshot']),
        'environment_snapshot_sha256': digest({key: value for key, value in environment['snapshot'].items() if key != 'boot_previous_runtime'}),
        'hosts': graph['hosts'],
        'managed_audit_sha256': validate_control_audit(audit_raw, expected_audit, restart=restart),
    }
    return stable


def validate_control_graph(graph, paths, identities, *, expected_audit=None, restart=False):
    """Existing live entrypoint remains a wrapper around captured-input policy."""
    return validate_captured_control_graph(graph, identities,
        journal_raw=private_read(paths.journal_file), applied_raw=private_read(paths.applied_file),
        audit_raw=read_audit(AUDIT), expected_audit=expected_audit, restart=restart)


def assert_control_graph(engine, prefix, paths, service, identities, expected=None, *, restart=False):
    """Fresh SQL/local receipts only: callable while both locks exclude HTTP."""
    graph = read_control_graph(engine, prefix, service, identities['request_id'])
    current = validate_control_graph(graph, paths, identities,
                                     expected_audit=expected['managed_audit_sha256'] if expected is not None else None,
                                     restart=restart)
    if expected is not None:
        if restart:
            assert set(current) == set(expected)
            for field in set(current) - {'environment', 'hosts', 'environment_full_snapshot_sha256', 'managed_audit_sha256'}:
                assert current[field] == expected[field], 'control restart authority changed: ' + field
            for field in set(current['environment']) - {'runtime_generation'}:
                assert current['environment'][field] == expected['environment'][field], 'control restart environment changed'
            assert current['environment']['runtime_generation'] > expected['environment']['runtime_generation']
            previous_hosts = {row['id']: row['generation'] for row in expected['hosts']}
            current_hosts = {row['id']: row['generation'] for row in current['hosts']}
            assert len(previous_hosts) == len(expected['hosts']) and len(current_hosts) == len(current['hosts'])
            claim_host = expected['claim']['host_id']
            assert set(current_hosts) == set(previous_hosts) | {claim_host}, 'control restart host identities changed'
            if claim_host not in previous_hosts:
                assert current_hosts[claim_host] == 2, 'control restart first host generation changed'
            assert all(current_hosts[host] >= generation for host, generation in previous_hosts.items()), 'control restart host generation regressed'
        else:
            assert current == expected, 'control authority changed across command boundary'
    return current


def validate_control_terminal(applied, request_id):
    """The existing terminal API assertions, usable on a captured response."""
    assert applied['request_id'] == request_id
    assert applied['state'] == 'applied' and applied['terminal_outcome'] == 'applied-normal'
    assert applied['publication'] == 'published' and applied['approval_supported'] is False and applied['failure'] is None
    assert applied['candidate_state'] == 'published' and applied['attempt_phase'] == 'reported-terminal'
    assert applied['desired_revision_id'] == applied['verified_running_revision_id'] == applied['revision_id']


def assert_control_authority(engine, prefix, paths, service, request, key, request_id, expected=None, *, restart=False):
    code, payload = request('/api/package_update_status?request_id=' + request_id, key=key)
    assert code == 200
    applied = json.loads(payload)
    validate_control_terminal(applied, request_id)
    current = assert_control_graph(engine, prefix, paths, service, applied, expected, restart=restart)
    return current, applied
