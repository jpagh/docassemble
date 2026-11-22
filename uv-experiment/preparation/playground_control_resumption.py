"""Supplemental restart proof primitives, not installation or admission authority.

Runner/image inspection binds the supplemental boot separately from live cuts.
Repository source hashes alone do not attest rebuilt-image execution.
"""
import fcntl
import os
import re
import uuid
import time
from pathlib import Path

import playground_control_authority as authority
from playground_control_audit import audit_span
from playground_control_handoff import (
    AUTHORITY_FIELDS, BASE, MAX_BYTES, ControlHandoff, _decode, _metadata,
    _open_directory, _same_path, canonical, checked_read, private_read, read_source_bytes, sha,
    source_sha256, validate_binding, producer_source_manifest, read_credential_context,
    credential_context_temporaries,
)

# Fixed firstparty inventory; runtime libraries use the verified image contract.
# Actual rebuilt-image event/origin verification is still an independent gate.
from docassemble_executor.resumption_authorization import (
    SOURCE_PATHS, LOCAL_INPUTS, AUTHORIZATION_FIELDS, _hex, _positive,
    _input_hashes, validate_boot_identity, validate_authorization,
)
CUT_FIELDS = {'authority', 'host_observations', 'local_status', 'http_status', 'terminal_api', 'admission',
              'admission_identity', 'ready', 'ready_http', 'role_processes', 'local_inputs_sha256', 'boot'}
EVENT_FIELDS = CUT_FIELDS | {'reconciliation', 'resumption', 'role_checks', 'schema', 'nonce', 'session_id', 'collection'}
EVENT_RECORD_FIELDS = {'format', 'binding', 'authorization_sha256', 'checkpoint_sha256', 'proof_sha256',
                       'audit_sha256', 'event'}


def read_local_inputs(paths):
    """Actual root-private bytes; no local state repair or product writes."""
    return {'journal': private_read(paths.journal_file), 'applied': private_read(paths.applied_file),
            'reported': private_read(paths.state_dir / 'publication-reported.json'),
            'installation_host': private_read(paths.state_dir / 'installation-host.json')}


def _local_identity(inputs, original):
    assert set(inputs) == set(LOCAL_INPUTS)
    assert authority.captured_json(inputs['reported']) == original['claim'], 'reported identity changed'
    assert authority.captured_json(inputs['installation_host']) == {'id': original['claim']['host_id']}, 'installation host changed'
    return {name: sha(raw) for name, raw in inputs.items()}


class ResumptionLockBusy(BlockingIOError):
    """Only authenticated existing proof-lock contention is pending for event."""


class ControlResumptionChain(ControlHandoff):
    """Open only an existing checkpoint chain; no stage claim or completion."""
    def __init__(self, binding, base=BASE, *, wait_seconds=0):
        super().__init__(binding, 'control-checkpoint', base)
        assert 0 <= wait_seconds <= 0.25
        self.wait_seconds = wait_seconds

    def _open_locked(self):
        # Unlike install dispatch, never create a base, run directory or lock.
        self.parent = _open_directory(self.base.parent)
        self.base_fd = os.open(self.base.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.parent)
        _metadata(self.base_fd, directory=True)
        self.directory = os.open(self.binding['run_id'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.base_fd)
        _metadata(self.directory, directory=True)
        self.lock = os.open('lock', os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory)
        _metadata(self.lock)
        self._paths()
        deadline = time.monotonic() + self.wait_seconds
        while True:
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as error:
                if time.monotonic() >= deadline:
                    raise ResumptionLockBusy(*error.args) from error
                time.sleep(min(0.02, max(0, deadline - time.monotonic())))

    def __enter__(self):
        try:
            self._open_locked()
            self.previous, self.predecessor_hash = self._completion('checkpoint-complete.json')
            return self
        except BaseException:
            self.__exit__()
            raise

    def complete(self, *_):
        raise AssertionError('resumption chain cannot complete installation stages')


class ControlResumptionArm(ControlResumptionChain):
    """Existing chain lock and one attempt, outside the unchanged STAGES dispatch."""
    def __init__(self, binding, base=BASE):
        super().__init__(binding, base)
        self._arm_attempted = False

    def __enter__(self):
        try:
            self._open_locked()
            self.started_hash = self._publish('authorization.started', {'format': 1, 'binding': self.binding})
            self.previous, self.predecessor_hash = self._completion('checkpoint-complete.json')
            return self
        except BaseException:
            self.__exit__()
            raise

    def arm(self, engine, prefix, paths, service, *, preparation, preboot, image_id, producer_sources):
        """Fresh original authority/audit preflight, then immutable private authorization.

        Trusted runner supplies its actual /proc/Docker/image/source observations;
        independently authorized rebuilt-image execution remains a gate.
        """
        assert not self._arm_attempted, 'authorization attempt already consumed'
        self._arm_attempted = True
        self._paths()
        assert self.binding['source_sha256'] == source_sha256(preparation), 'original proof source changed'
        assert producer_sources == producer_source_manifest(preparation), 'producer repository sources changed'
        validate_boot_identity(preboot)
        _hex(image_id)
        original = self.previous['proof']['authority']
        assert original['original_zip_sha256'] == self.binding['zip_sha256']
        graph, _ = authority.read_control_capture(engine, prefix, service, original['applied']['request_id'])
        inputs = read_local_inputs(paths)
        with audit_span(authority.AUDIT) as raw_audit:
            current = authority.validate_captured_control_graph(graph, original['applied'],
                journal_raw=inputs['journal'], applied_raw=inputs['applied'], audit_raw=raw_audit,
                expected_audit=original['managed_audit_sha256'])
            assert current == original, 'arm original authority changed'
            hosts = _hosts(original['hosts'])
            assert original['claim']['host_id'] not in hosts, 'arm requires absent original claim host'
            input_hashes = _local_identity(inputs, original)
            # Revalidate chain and bytes after preflight. Failure consumes the attempt.
            previous, checkpoint_hash = self._completion('checkpoint-complete.json')
            assert checkpoint_hash == self.predecessor_hash and previous['proof'] == self.previous['proof']
            assert sha(checked_read(self.directory, 'authorization.started')) == self.started_hash
            assert read_local_inputs(paths) == inputs
            graph_close, _ = authority.read_control_capture(engine, prefix, service, original['applied']['request_id'])
            assert graph_close == graph, 'arm authority superseded during preflight'
        value = {'format': 1, 'binding': self.binding, 'started_sha256': self.started_hash,
                 'checkpoint_sha256': checkpoint_hash, 'proof_sha256': sha(canonical(previous['proof'])),
                 'nonce': uuid.uuid4().hex + uuid.uuid4().hex, 'image_id': image_id,
                 'producer_sources': producer_sources, 'preboot': preboot, 'local_inputs_sha256': input_hashes}
        validate_authorization(value, self.binding)
        authorization_hash = self._publish('authorization.json', value)
        # This is authorization, not autonomous event publication. Original
        # durable hard-link semantics are retained; failure cannot be rearmed.
        self._paths()
        self._publish_locator({'run_id': self.binding['run_id'], 'authorization_sha256': authorization_hash})
        return value

    def _publish_locator(self, value):
        raw = canonical(value)
        temporary = '.armed-' + uuid.uuid4().hex
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.base_fd)
        try:
            with os.fdopen(fd, 'wb') as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            self._paths()
            os.link(temporary, 'armed.json', src_dir_fd=self.base_fd, dst_dir_fd=self.base_fd, follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=self.base_fd)
            os.fsync(self.base_fd)
        assert checked_read(self.base_fd, 'armed.json') == raw


def _hosts(rows):
    assert isinstance(rows, list) and len(rows) <= authority.MAX_ROWS
    result = {}
    for row in rows:
        assert isinstance(row['id'], str) and 0 < len(row['id']) <= 255 and row['id'] not in result, 'duplicate/invalid host'
        _positive(row['generation'])
        result[row['id']] = row['generation']
    return result


def _protected(current, original):
    assert set(current) == set(original) == AUTHORITY_FIELDS
    mutable = {'environment', 'environment_full_snapshot_sha256', 'hosts', 'managed_audit_sha256'}
    for name in set(original) - mutable:
        assert canonical(current[name]) == canonical(original[name]), 'resumption immutable authority changed: ' + name
    assert set(current['environment']) == set(original['environment'])
    for name in set(original['environment']) - {'runtime_generation'}:
        assert canonical(current['environment'][name]) == canonical(original['environment'][name]), 'resumption environment changed'
    generation = original['environment']['runtime_generation']
    _positive(generation)
    _positive(current['environment']['runtime_generation'])
    assert current['environment']['runtime_generation'] == generation + 2, 'resumption environment sequence changed'


def _processes(processes):
    from docassemble_executor.roles import INFRASTRUCTURE_ROLES, RUNTIME_ROLES
    assert set(processes) == set(INFRASTRUCTURE_ROLES + RUNTIME_ROLES), 'incomplete resumption roles'
    for identities in processes.values():
        assert isinstance(identities, list) and 0 < len(identities) <= 4096
        assert len({tuple(pair) for pair in identities}) == len(identities)
        for pair in identities:
            assert isinstance(pair, list) and len(pair) == 2
            assert all(isinstance(value, str) and re.fullmatch('[1-9][0-9]{0,19}', value) for value in pair)


def _normal_observation(observation, original, generation):
    _positive(observation['host_generation'])
    for name, value in {'host_id': original['claim']['host_id'], 'attempt_id': original['applied']['attempt_id'],
                        'desired_revision_id': original['applied']['revision_id'],
                        'verified_running_revision_id': original['applied']['revision_id'], 'runtime_kind': 'normal',
                        'runtime_generation': generation, 'installation': 'verified-running',
                        'normal_ready': True, 'active': False, 'failure': None, 'attempt_phase': 'succeeded',
                        'recovery_available': False, 'diverged': False}.items():
        assert observation[name] == value and type(observation[name]) is type(value), 'resumption SQL observation changed: ' + name
    if 'terminal_outcome' in observation:
        assert observation['terminal_outcome'] == 'applied-normal', 'resumption terminal observation changed'


def _cut(cut, original, authorization, audit_raw, *, coherent=True):
    current = cut['authority']
    _protected(current, original)
    assert set(cut['terminal_api']) == {'code', 'status'} and type(cut['terminal_api']['code']) is int and cut['terminal_api']['code'] == 200
    terminal = cut['terminal_api']['status']
    authority.validate_control_terminal(terminal, original['applied']['request_id'])
    assert {name: terminal[name] for name in authority.IDENTITIES} == original['applied']
    assert authority.validate_control_audit(audit_raw, original['managed_audit_sha256'], restart=True) == current['managed_audit_sha256']
    assert cut['local_inputs_sha256'] == authorization['local_inputs_sha256'], 'resumption private bytes changed'
    validate_boot_identity(cut['boot'])
    assert cut['boot']['executable'] == authorization['preboot']['executable']
    assert any(cut['boot'][name] != authorization['preboot'][name] for name in ('kernel_boot_id', 'pid_namespace', 'pid1_start_tick')), 'resumption preboot replay'
    assert cut['ready'] is True and cut['ready_http'] == {'code': 200, 'body': 'OK'}, 'resumption not ready'
    assert type(cut['ready_http']['code']) is int
    assert cut['admission'] == {'mode': 'open', 'detail': 'verified service', 'consumers': True}, 'resumption admission closed'
    assert cut['admission']['consumers'] is True
    assert set(cut['admission_identity']) == {'device', 'inode'}
    assert type(cut['admission_identity']['device']) is int and cut['admission_identity']['device'] >= 0
    _positive(cut['admission_identity']['inode'])
    _processes(cut['role_processes'])
    hosts = _hosts(current['hosts'])
    observations = _hosts(cut['host_observations'])
    assert hosts == observations
    previous = _hosts(original['hosts'])
    claim_host = original['claim']['host_id']
    assert claim_host not in previous and set(hosts) == set(previous) | {claim_host}, 'resumption host identities changed'
    assert all(hosts[name] >= sequence for name, sequence in previous.items()), 'resumption host regressed'
    for row in cut['host_observations']:
        assert set(row) == {'id', 'generation', 'observation'}
        assert row['observation']['host_id'] == row['id']
        assert type(row['observation']['host_generation']) is int and row['observation']['host_generation'] == row['generation']
    observation = next(row['observation'] for row in cut['host_observations'] if row['id'] == claim_host)
    revision, attempt = original['applied']['revision_id'], original['applied']['attempt_id']
    for projection in (cut['local_status'], cut['http_status']):
        assert projection['mode'] == 'normal' and projection['normal_ready'] is True
        assert projection['runtime_state'] == 'locked' and projection['locked_converged'] is True
        assert projection['journal_phase'] == 'verified'
        assert projection['desired_revision'] == projection['applied_revision'] == projection['verified_running_revision'] == revision
        assert projection['role_processes'] == cut['role_processes']
        health = projection['role_health']
        assert len(health) == len(cut['role_processes']) and {row['name'] for row in health} == set(cut['role_processes'])
        assert all(row['ok'] is True for row in health)
        published = projection['publication']
        if coherent:
            assert canonical(published) == canonical(observation), 'mixed SQL/local/HTTP publication'
        _normal_observation(published, original, current['environment']['runtime_generation'])
        for name in ('host_id', 'host_generation', 'desired_revision_id', 'verified_running_revision_id',
                     'attempt_id', 'runtime_kind', 'runtime_generation'):
            assert projection[name] == published[name] and type(projection[name]) is type(published[name]), 'local/HTTP runtime observation changed'
    assert cut['http_status']['controller_alive'] is True and cut['http_status']['admission'] == cut['admission']
    _normal_observation(observation, original, current['environment']['runtime_generation'])
    return hosts


def validate_resumption_event(event, original, authorization, audit_raw):
    """Historical exact first event; never replace original proof with this value."""
    assert set(event) == EVENT_FIELDS and len(canonical(event)) <= MAX_BYTES
    validate_authorization(authorization, authorization['binding'])
    hosts = _cut(event, original, authorization, audit_raw)
    claim_host = original['claim']['host_id']
    assert hosts[claim_host] == 2, 'resumption event is not first host sequence 2'
    reconcile, resumed = event['reconciliation'], event['resumption']
    generation = original['environment']['runtime_generation']
    for projection, sequence, runtime_generation, ready, kind in (
            (reconcile, 1, generation + 1, False, 'observed-maintenance'),
            (resumed, 2, generation + 2, True, 'resumed-normal')):
        assert type(projection['host_generation']) is int and projection['host_generation'] == sequence
        assert type(projection['runtime_generation']) is int and projection['runtime_generation'] == runtime_generation
        assert projection['host_id'] == claim_host and projection['reconciliation'] == kind
        assert projection['normal_ready'] is ready and projection['local_receipt_bound'] is True
        assert projection['local_applied_revision_id'] == original['applied']['revision_id']
        assert projection['local_attempt_id'] == original['applied']['attempt_id']
    assert canonical(resumed) == canonical(event['local_status']['publication']), 'resumption publication changed'
    for projection in (event['local_status'], event['http_status']):
        for name in ('reconciliation', 'local_receipt_bound', 'local_applied_revision_id', 'local_attempt_id'):
            assert projection[name] == resumed[name] and type(projection[name]) is type(resumed[name])
    assert event['role_checks'] == event['local_status']['role_health']
    assert event['schema'] == event['local_status']['database'] and event['schema']['status'] in ('compatible', 'unproven')
    assert event['nonce'] == authorization['nonce']
    _hex(event['session_id'], 32)
    assert set(event['collection']) == {'started_ns', 'finished_ns'}
    start, finish = event['collection']['started_ns'], event['collection']['finished_ns']
    _positive(start)
    _positive(finish)
    assert 0 <= finish - start <= 5_000_000_000, 'resumption event budget exceeded'
    return hosts


def _validate_live(cut, event, original, authorization, audit_raw, *, previous_hosts=None, coherent=True):
    """Supplemental coherent live predicates only, not full runtime/material checks.

    Caller must first authenticate the private event, bracket actual collection,
    retain admission FD continuity and perform full outer runtime verification.
    """
    assert set(cut) == CUT_FIELDS and len(canonical(cut)) <= MAX_BYTES
    validate_resumption_event(event, original, authorization, audit_raw)
    hosts = _cut(cut, original, authorization, audit_raw, coherent=coherent)
    assert cut['boot'] == event['boot'], 'live boot changed'
    assert cut['admission_identity'] == event['admission_identity'], 'live admission epoch changed'
    assert cut['role_processes'] == event['role_processes'], 'live role incarnation changed'
    assert cut['authority']['environment'] == event['authority']['environment']
    assert cut['authority']['environment_full_snapshot_sha256'] == event['authority']['environment_full_snapshot_sha256']
    floor = _hosts(event['authority']['hosts'])
    if previous_hosts is not None:
        assert set(previous_hosts) == set(floor)
        for value in previous_hosts.values():
            _positive(value)
        assert all(previous_hosts[name] >= floor[name] for name in floor), 'previous live host regressed'
        floor = previous_hosts
    assert all(hosts[name] >= value for name, value in floor.items()), 'live host regressed'
    for projection in (cut['local_status'], cut['http_status']):
        assert projection['publication']['host_generation'] >= floor[original['claim']['host_id']], 'live projection regressed'
    return hosts


def validate_resumption_live(cut, event, original, authorization, audit_raw, *, previous_hosts=None):
    return _validate_live(cut, event, original, authorization, audit_raw, previous_hosts=previous_hosts)


def validate_resumption_live_eligibility(cut, event, original, authorization, audit_raw, *, previous_hosts=None):
    """Refuse unhealthy/foreign inputs before classifying periodic mixing.

    This is not cut acceptance: publication equality is deliberately left to the
    short window. Every actual SQL/local/HTTP observation is independently normal.
    """
    return _validate_live(cut, event, original, authorization, audit_raw,
                          previous_hosts=previous_hosts, coherent=False)


def validate_coherent_control_window(first_graph, first_hosts, second_graph, second_hosts):
    """Short SQL bracket only; outer material verification must not pin host turns."""
    assert first_graph == second_graph and canonical(first_hosts) == canonical(second_hosts), 'control publication superseded in coherent window'
    assert _hosts(first_graph['hosts']) == _hosts(first_hosts)


def read_authorized_event(chain, preparation):
    """Authenticate fixed private records and exact audit; no publication or retry."""
    chain._paths()
    previous, checkpoint_hash = chain._completion('checkpoint-complete.json')
    raw = checked_read(chain.directory, 'authorization.json')
    authorization = _decode(raw)
    validate_authorization(authorization, chain.binding)
    assert chain.binding['source_sha256'] == source_sha256(preparation)
    assert authorization['producer_sources'] == producer_source_manifest(preparation)
    assert authorization['checkpoint_sha256'] == checkpoint_hash
    assert authorization['proof_sha256'] == sha(canonical(previous['proof']))
    started = checked_read(chain.directory, 'authorization.started')
    assert _decode(started) == {'format': 1, 'binding': chain.binding}
    assert authorization['started_sha256'] == sha(started)
    locator_raw = checked_read(chain.base_fd, 'armed.json')
    locator = _decode(locator_raw)
    assert locator == {'run_id': chain.binding['run_id'], 'authorization_sha256': sha(raw)}
    record_raw = checked_read(chain.directory, 'resumption-event.json')
    record = _decode(record_raw)
    assert set(record) == EVENT_RECORD_FIELDS and type(record['format']) is int and record['format'] == 1
    assert record['binding'] == chain.binding and record['authorization_sha256'] == sha(raw)
    assert record['checkpoint_sha256'] == checkpoint_hash and record['proof_sha256'] == authorization['proof_sha256']
    audit_raw = checked_read(chain.directory, 'resumption-audit.bin')
    assert sha(audit_raw) == record['audit_sha256']
    validate_resumption_event(record['event'], previous['proof']['authority'], authorization, audit_raw)
    assert checked_read(chain.directory, 'authorization.json') == raw
    assert checked_read(chain.directory, 'authorization.started') == started
    assert checked_read(chain.directory, 'resumption-event.json') == record_raw
    assert checked_read(chain.directory, 'resumption-audit.bin') == audit_raw
    assert checked_read(chain.base_fd, 'armed.json') == locator_raw
    assert chain._completion('checkpoint-complete.json')[1] == checkpoint_hash
    chain._paths()
    return authorization, record['event']
