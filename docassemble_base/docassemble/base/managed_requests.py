"""Durable request orchestration; no runtime, builder or HTTP imports.

Lock order: environment, request, candidate. Publication is the only intent
writer. A lease fences SQL publication; it is never proof that a process exited.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
import hashlib
import hmac
import re
import uuid
from typing import Any

from sqlalchemy import select, update

from docassemble.base.managed_preparation import PreparationError, digest

TERMINAL = frozenset(('applied', 'failed', 'pending_approval'))
ROUTINE = frozenset(('add', 'update', 'remove'))
HUMAN = frozenset(('config', 'repair', 'upgrade', 'rollback'))
DOMAIN = b'docassemble:managed-request:v1:'
# Initial claim plus two bounded recoveries; publication remains unique.
MAX_CONTINUATION_CLAIMS = 3


# Fixed domain diagnostics from registry/direct/Git/private-index builders only.
# Never transport arbitrary exception text or captured tool output.
PREPARATION_REFUSALS = frozenset((
    'Git checkout identity mismatch',
    'Git credential reference unavailable; reauthorize or provide a new source',
    'Git credentials require the restricted in-process preparation worker',
    'Git distributions require public source policy',
    'Git source changes require explicit replacement',
    'Git subdirectory unavailable',
    'Git tag moved; explicit source replacement required',
    'HTTPS Git source unavailable; verify repository, ref and authorisation',
    'ambiguous Git ref; submit an explicit head or tag',
    'builder uv release mismatch',
    'built Git metadata identity mismatch',
    'built metadata identity mismatch',
    'coherent upgrade requires the approved public index policy',
    'cold-cache materialization mismatch',
    'cold-cache materialization requires protected Gunicorn executable',
    'committed Git source identity unavailable; explicit source replacement required',
    'conflicting distribution artifact sources',
    'conflicting image registry artifact',
    'declare explicit private index bindings for direct and transitive names',
    'direct URL artifact unavailable; submit a new URL or supported source through normal preparation and approval',
    'direct URL content changed; explicit Update required',
    'direct source changes require explicit replacement',
    'direct source is unavailable; provide an authorized replacement',
    'distribution artifact digest mismatch',
    'duplicate private distribution link',
    'exact core source baseline changed',
    'explicit artifact store configuration required',
    'explicit distribution name differs from archive metadata',
    'historical artifacts unavailable',
    'historical bundle identity mismatch',
    'historical cold materialization mismatch',
    'historical direct artifact unavailable',
    'historical image core mismatch',
    'historical target mismatch',
    'image baseline requires explicit operator configuration',
    'invalid Git credential context',
    'invalid disposable installation interpreter',
    'preparation builds require a dedicated non-root identity',
    'private build input digest mismatch',
    'private distribution SHA256 mismatch',
    'private distribution link invalid; submit a credential-free HTTPS artifact link',
    'private distribution snapshot requires 1 to 100 distribution links per bound name',
    'private index HTTPS request failed; verify TLS and source availability; no public fallback',
    'private index URLs must be distinct',
    'private index authentication denied (401/403); rotate or authorize the scoped credential',
    'private index credential reference unavailable; check exact source scope, owner and mode 0600',
    'private index credential root must be an explicit owner-only 0700 directory of 0600 reference files named for their index label',
    'private index link outside configured source; redirects and URL secrets unsupported',
    'private index requires a UTF-8 simple HTML page',
    'private index requires a credential-free HTTPS URL ending in /',
    'private index requires a valid credential-free HTTPS URL',
    'private index requires an operator credential reference for each selected index',
    'private index response exceeds snapshot limit',
    'private index source not found (404); no public fallback',
    'private index unavailable or redirect rejected; no public fallback',
    'private indexes require operator credential references',
    'private sdist requires valid matching archive metadata and an explicit PEP 517 build system',
    'private snapshot requires matching pure Python wheels or named sdists',
    'private snapshots require same-package HTTPS distribution links with SHA256; no URL secrets',
    'private wheel metadata invalid or mismatched; source replacement required',
    'public HTTPS Git ref not found',
    'registry preparation command failed',
    'resolved inventory mismatch',
    'retained artifact metadata does not satisfy declarations',
    'retained bytes mismatch',
    'retained direct source identity mismatch',
    'retained distribution identity mismatch',
    'retained file set mismatch',
    'retained historical core unavailable',
    'retained manifest mismatch',
    'rollback preparation requires the qualified non-root Python target',
    'selected release core inventory mismatch',
    'selected release core requires protected Gunicorn root',
    'source artifact digest mismatch',
    'substituted registry inventory mismatch',
    'unsupported artifact URL',
    'unsupported artifact redirect',
    'unsupported builder target, tool or index policy',
    'unsupported managed operation',
    'unsupported multi-version target lock',
    'unsupported private distribution snapshot policy',
    'unsupported transitive artifact; private distribution snapshot required',
    'unsupported transitive source; declare an explicit private binding or use registry requirements',
    'unsupported wheel-only target',
    'update/remove requires a retained parent solve',
    'uploaded distributions require public source policy',
))


def preparation_refusal(error):
    return str(error) if isinstance(error, PreparationError) and str(error) in PREPARATION_REFUSALS else 'preparation-failed'


def api_record_constraints_allow(info, clientip, referer):
    """Shared HTTP/continuation interpretation of existing origin constraints."""
    if not isinstance(info, dict):
        return False
    if len(info['constraints']) > 0:
        if info['method'] == 'ip' and clientip not in info['constraints']:
            return False
        if info['method'] == 'referer':
            if not referer:
                return False
            for constraint in info['constraints']:
                constraint = re.sub(r'^[\*]+|[\*]+$', '', constraint)
                constraint = re.escape(constraint)
                constraint = re.sub(r'\\\*+', '.*', constraint)
                referer = re.sub(r'\?.*', '', referer)
                referer = re.sub(r'^https?://([^/]*)/', r'\1', referer)
                if re.search(constraint, referer):
                    return True
            return False
    return True


def sign_context(secret: str | bytes, context: dict[str, Any]) -> dict[str, Any]:
    key = secret.encode() if isinstance(secret, str) else secret
    if not key:
        raise PreparationError('request authority binding invalid')
    return {'context': context, 'signature': hmac.new(
        key, DOMAIN + digest(context).encode(), hashlib.sha256).hexdigest()}


def verify_context(secret: str | bytes, binding: dict[str, Any]) -> dict[str, Any]:
    try:
        expected = sign_context(secret, binding['context'])['signature']
        if not hmac.compare_digest(expected, binding['signature']):
            raise ValueError()
        return binding['context']
    except (KeyError, TypeError, ValueError):
        raise PreparationError('request authority binding invalid') from None


def refusal(message: str) -> dict[str, Any]:
    code = {'forbidden': 'forbidden', 'stale candidate': 'stale',
            'candidate expired': 'expired', 'installation busy': 'busy',
            'idempotency key body mismatch': 'idempotency-conflict',
            'continuation_attempt_limit': 'continuation_attempt_limit',
            'lock_timeout': 'lock_timeout', 'statement_timeout': 'statement_timeout',
            'connect_timeout': 'connect_timeout'}.get(message, 'rejected')
    return {'code': code, 'error': message, 'http_status': 403 if code == 'forbidden' else 409}


@dataclass(frozen=True)
class RequestClaim:
    request_id: str
    owner: str
    fence: int


class ManagedRequests:
    def __init__(self, service):
        self.service = service
        self.table = service.tables['change_request']

    def _row(self, connection, request_id):
        row = connection.execute(select(self.table).where(
            self.table.c.id == request_id).with_for_update()).mappings().first()
        if not row:
            raise PreparationError('request not found')
        return dict(row)

    def _write(self, connection, row, **values):
        values['updated_at'] = self.service._now(connection)
        connection.execute(update(self.table).where(self.table.c.id == row['id']).values(**values))
        row.update(values)

    def submit(self, actor, declaration, key, *, secret, origin, upload=None, **options):
        """Insert request before candidate in preparation's existing SQL transaction.

        The deferred candidate FK is checked at commit. No queue-then-write gap,
        no duplicated preparation validation, and credential equality stays there.
        """
        operation = options.get('operation', 'add')
        if operation not in ROUTINE | HUMAN:
            raise PreparationError('unsupported managed operation')
        kind = 'routine' if operation in ROUTINE else 'prepare'
        request_id = str(uuid.uuid4())

        def write_ahead(connection, candidate_id, requester, change, caller_key, body_digest, inputs):
            environment = self.service._environment(connection)
            context = {'version': 1, 'request_id': request_id, 'candidate_id': candidate_id,
                       'actor_id': requester, 'kind': kind, 'operation': change, 'key': caller_key,
                       'request_digest': body_digest,
                       'inputs_digest': digest({k: v for k, v in inputs.items() if k != 'material_stores'}),
                       'restart': True, 'pre_change_checkpoint': inputs.get('pre_change_checkpoint', False),
                       'ownership_effects': inputs['ownership_effects'], 'origin': origin,
                       'incarnation': environment['snapshot'].get('cold_restore', {}).get('incarnation')}
            now = self.service._now(connection)
            connection.execute(self.table.insert().values(
                id=request_id, actor_id=requester, operation=change, kind=kind, key=caller_key,
                request_digest=body_digest, candidate_id=candidate_id,
                authority_binding=sign_context(secret, context), state='queued', fence=0,
                publication_key='routine:' + request_id, created_at=now, updated_at=now))

        if getattr(self.service, 'request_write_ahead', None) is not None:
            raise PreparationError('request submission busy')
        self.service.request_write_ahead = write_ahead
        try:
            if upload is not None:
                candidate_id = self.service.prepare_zip(actor, upload, key,
                    declaration=declaration, pre_change_checkpoint=options.get('pre_change_checkpoint', False))
            else:
                candidate_id = self.service.prepare(actor, declaration, key, **options)
        finally:
            del self.service.request_write_ahead
        with self.service.engine.begin() as connection:
            self.service._environment(connection)
            row = connection.execute(select(self.table).where(
                self.table.c.candidate_id == candidate_id, self.table.c.kind == kind)).mappings().first()
            if not row:
                # A pre-ticket preview is never retroactively made auto-applicable.
                raise PreparationError('candidate has no managed request')
            return row['id']

    def command(self, actor, action, key, *, secret, origin, candidate_id=None,
                result_digest=None, revision_id=None, acknowledge_database_unchanged=False):
        """Explicit approve/retry are separate atomic commands, never continuations."""
        request_id = str(uuid.uuid4())
        def write_ahead(connection, requester, candidate, body_digest, ready_digest, caller_key):
            nonlocal request_id
            existing = connection.execute(select(self.table).where(
                self.table.c.actor_id == requester, self.table.c.kind == action,
                self.table.c.key == caller_key)).mappings().first()
            if existing:
                if existing['request_digest'] != body_digest or existing['candidate_id'] != candidate:
                    raise PreparationError('idempotency key body mismatch')
                request_id = existing['id']
                return
            parent = connection.scalar(select(self.table.c.id).where(
                self.table.c.candidate_id == candidate, self.table.c.kind.in_(('routine', 'prepare'))))
            change = self.service._candidate(connection, candidate)['operation']
            context = {'version': 1, 'request_id': request_id, 'actor_id': requester,
                       'candidate_id': candidate, 'kind': action, 'operation': change,
                       'key': caller_key, 'request_digest': body_digest, 'origin': origin}
            now = self.service._now(connection)
            connection.execute(self.table.insert().values(
                id=request_id, actor_id=requester, operation=change, kind=action, key=caller_key,
                request_digest=body_digest, candidate_id=candidate, parent_request_id=parent,
                authority_binding=sign_context(secret, context), state='applying', fence=0,
                result_digest=ready_digest, publication_key=caller_key, created_at=now, updated_at=now))
        def associate(connection, publication):
            row = self._row(connection, request_id)
            self._write(connection, row, revision_id=publication['revision_id'], attempt_id=publication['attempt_id'])
        self.service.command_write_ahead = write_ahead
        self.service.request_result = associate
        try:
            if action == 'approve':
                self.service.approve(actor, candidate_id, result_digest, key,
                    acknowledge_database_unchanged=acknowledge_database_unchanged)
            else:
                self.service.retry(actor, revision_id, key)
        finally:
            del self.service.command_write_ahead
            del self.service.request_result
        return request_id

    def find(self, *, candidate_id=None, attempt_id=None):
        with self.service.engine.connect() as connection:
            query = select(self.table.c.id)
            if attempt_id:
                query = query.where(self.table.c.attempt_id == attempt_id)
            else:
                query = query.where(self.table.c.candidate_id == candidate_id,
                                    self.table.c.kind.in_(('routine', 'prepare')))
            return connection.scalar(query)

    def reconcile(self, connection, environment, row):
        """Observe database truth only, always the named publication and attempt."""
        if row['state'] in TERMINAL:
            return
        candidate = self.service._candidate(connection, row['candidate_id'])
        records = self.service.tables['retry_result' if row['kind'] == 'retry' else 'publication_result']
        publication = connection.execute(select(records).where(
            records.c.actor_id == row['actor_id'], records.c.key == row['publication_key'])).mappings().first()
        if publication:
            expected = (row['request_digest'] if row['kind'] in ('approve', 'retry') else
                        digest({'candidate_id': row['candidate_id'], 'result_digest': row['result_digest']}))
            if ((row['kind'] != 'retry' and publication['candidate_id'] != row['candidate_id']) or
                    publication['request_digest'] != expected or
                    candidate['result_digest'] != row['result_digest']):
                raise PreparationError('request publication binding invalid')
            if row['attempt_id'] and (row['attempt_id'] != publication['attempt_id'] or
                                      row['revision_id'] != publication['revision_id']):
                raise PreparationError('request attempt binding invalid')
            self._write(connection, row, state='applying', revision_id=publication['revision_id'],
                        attempt_id=publication['attempt_id'])
        if row['attempt_id']:
            attempts = self.service.tables['installation_attempt']
            attempt = connection.execute(select(attempts).where(
                attempts.c.id == row['attempt_id'])).mappings().first()
            if not attempt or attempt['revision_id'] != row['revision_id']:
                raise PreparationError('request attempt binding invalid')
            terminal = attempt['record'].get('terminal', {})
            outcome = terminal.get('outcome')
            identity = terminal.get('identity', {})
            if outcome == 'applied-normal' and attempt['record'].get('phase') == 'succeeded':
                if (identity.get('attempt_id') != row['attempt_id'] or identity.get('revision_id') != row['revision_id'] or
                        terminal.get('normal_verified') is not True or terminal.get('child_safe') is not True):
                    raise PreparationError('request terminal binding invalid')
                self._write(connection, row, state='applied', outcome=outcome, failure=None)
            elif attempt['record'].get('phase') in ('failed', 'aborted', 'blocked') and outcome in (
                    'failed-stopped', 'aborted-before-sync', 'blocked'):
                self._write(connection, row, state='failed', outcome=outcome,
                            failure=refusal('installation failed'))
            # Unknown/blocked/materialized-stopped work remains fenced and visible.
            return
        if candidate['state'] in ('failed', 'cancelled', 'expired'):
            self._write(connection, row, state='failed', failure=refusal({
                'failed': (row.get('failure') or {}).get('error', 'preparation-failed'), 'cancelled': 'candidate cancelled',
                'expired': 'candidate expired'}[candidate['state']]))
            return
        if candidate['state'] == 'published':
            self._write(connection, row, state='failed', failure=refusal('request publication binding invalid'))
            return
        if candidate['state'] in ('preparing', 'ready') and row['state'] == 'queued':
            self._write(connection, row, state='preparing')
        if candidate['state'] == 'ready':
            if candidate['result_digest'] != digest({'inputs': candidate['inputs'], 'result': candidate['result']}):
                self._write(connection, row, state='failed', failure=refusal('readiness digest mismatch'))
            elif candidate['expires_at'] <= self.service._now(connection):
                self._write(connection, row, state='failed', failure=refusal('candidate expired'))
            elif not self.service._fresh(environment, candidate, connection):
                self._write(connection, row, state='failed', failure=refusal('stale candidate'))
            elif row['kind'] == 'prepare':
                self._write(connection, row, state='pending_approval', result_digest=candidate['result_digest'])
        elif candidate['state'] == 'preparing':
            workers = self.service.tables['preparation_worker']
            worker = connection.execute(select(workers).where(workers.c.candidate_id == candidate['id'],
                workers.c.fence == candidate['fence'])).mappings().first()
            if worker and worker['exited']:
                self._write(connection, row, state='failed', failure=refusal('preparation-failed'))

    def discover(self):
        with self.service.engine.begin() as connection:
            environment = self.service._environment(connection)
            ids = list(connection.scalars(select(self.table.c.id).where(
                self.table.c.state.in_(('queued', 'preparing', 'applying'))).order_by(self.table.c.id)))
            eligible = []
            for request_id in ids:
                row = self._row(connection, request_id)
                self.reconcile(connection, environment, row)
                if row['state'] in ('preparing', 'applying') and row['kind'] == 'routine' and not row['attempt_id']:
                    candidate = self.service._candidate(connection, row['candidate_id'])
                    if candidate['state'] == 'ready':
                        eligible.append(request_id)
            return eligible

    def claim(self, request_id):
        """Caller must hold the existing process-tree singleton before recovery.

        The singleton proves the previous continuation and descendants exited;
        taking EnvironmentState then reading publication_result resolves any
        prior transaction before another claim can publish with the stable key.
        """
        with self.service.engine.begin() as connection:
            environment = self.service._environment(connection)
            row = self._row(connection, request_id)
            self.reconcile(connection, environment, row)
            candidate = self.service._candidate(connection, row['candidate_id'])
            if (row['kind'] != 'routine' or row['state'] not in ('preparing', 'applying') or
                    row['attempt_id'] or candidate['state'] != 'ready'):
                return None
            now = self.service._now(connection)
            if row['claim_until'] and row['claim_until'] > now:
                return None
            if row['fence'] >= MAX_CONTINUATION_CLAIMS:
                self._write(connection, row, state='failed', failure=refusal('continuation_attempt_limit'))
                return None
            owner = str(uuid.uuid4())
            self._write(connection, row, state='applying', result_digest=candidate['result_digest'],
                        fence=row['fence'] + 1, claim_owner=owner, claim_until=now + timedelta(seconds=30))
            return RequestClaim(request_id, owner, row['fence'])

    def launch_binding(self, request_id):
        with self.service.engine.begin() as connection:
            self.service._environment(connection)
            row = self._row(connection, request_id)
            candidate = self.service._candidate(connection, row['candidate_id'])
            return {'id': row['id'], 'fence': row['fence'],
                    'result_digest': row['result_digest'] or candidate['result_digest']}

    def guard(self, connection, claim, actor, candidate_id, result_digest, key):
        row = self._row(connection, claim.request_id)
        if (row['state'] != 'applying' or row['fence'] != claim.fence or
                row['claim_owner'] != claim.owner or row['claim_until'] <= self.service._now(connection) or
                row['actor_id'] != actor or row['candidate_id'] != candidate_id or
                row['result_digest'] != result_digest or row['publication_key'] != key):
            raise PreparationError('request claim no longer authorized')
        return row

    def associate(self, connection, claim, publication):
        row = self.guard(connection, claim, publication['actor_id'], publication['candidate_id'],
                         self._row(connection, claim.request_id)['result_digest'], publication['key'])
        self._write(connection, row, revision_id=publication['revision_id'], attempt_id=publication['attempt_id'])

    def fail_claim(self, claim, message, *, authority_lost=False):
        with self.service.engine.begin() as connection:
            self.service._environment(connection)
            row = self._row(connection, claim.request_id)
            if row['state'] != 'applying' or row['fence'] != claim.fence or row['claim_owner'] != claim.owner:
                return
            # Authority loss alone parks. Material/integrity refusals remain failures.
            self._write(connection, row, state='pending_approval' if authority_lost else 'failed',
                        failure=refusal(message))

    def status(self, actor, request_id, *, api=False):
        # GET never claims, binds readiness, publishes or settles history.
        with self.service.engine.begin() as connection:
            self.service._environment(connection)
            row = self._row(connection, request_id)
            candidate = self.service._candidate(connection, row['candidate_id'])
            self.service._authorize(connection, actor, 'status', candidate)
        candidate_status = self.service.status(actor, row['candidate_id'], read_only=True)
        if row['attempt_id']:
            from docassemble.base.managed_direct import redact_direct_result
            candidate_status['preview'] = redact_direct_result(candidate['result'])
        publication = (self.service.publication_status(actor, attempt_id=row['attempt_id'])
                       if row['attempt_id'] else {})
        return envelope(row, candidate_status, publication, api=api)


def envelope(row, candidate, publication, *, api=False):
    """One explicit wire shape; SQL published is applying, never applied."""
    result = {key: candidate.get(key) for key in (
        'stale', 'ready_at', 'expires_at', 'preview', 'intent_change', 'warnings', 'runtime', 'config_drift')}
    for key in ('runtime', 'config_drift'):
        result[key] = publication.get(key, result[key])
    checkpoint = dict(candidate.get('checkpoint') or {})
    checkpoint['result'] = publication.get('checkpoint')
    result.update(request_id=row['id'], parent_request_id=row.get('parent_request_id'),
        id=row['candidate_id'], candidate_id=row['candidate_id'], operation=row['operation'],
        state=row['state'], candidate_state=candidate['state'], revision_id=row['revision_id'],
        desired_revision_id=publication.get('desired_revision_id', candidate.get('desired_revision_id')),
        attempt_id=row['attempt_id'], attempt_phase=publication.get('attempt_phase'),
        result_digest=row['result_digest'] or candidate.get('result_digest'),
        publication='published' if row['revision_id'] else None,
        installation_requested=bool(row['attempt_id']),
        installation=publication.get('installation', 'not-requested'), terminal=row['state'] in TERMINAL,
        terminal_outcome=row['outcome'], approval_supported=bool(row['state'] == 'pending_approval' and
            candidate.get('approval_supported')), retry_supported=publication.get('retry_supported', False),
        verified_running_revision_id=publication.get('verified_running_revision_id'),
        restart={'requested': True, 'required': True, 'state': (
            'completed' if row['state'] == 'applied' else 'not_completed' if row['state'] == 'failed' and row['attempt_id']
            else 'in_progress' if publication.get('installation') == 'in-progress'
            else 'unknown' if row['attempt_id'] and publication.get('installation') not in ('pending', 'in-progress', 'verified-running')
            else 'pending' if row['attempt_id'] else 'not_started')},
        checkpoint=checkpoint, failure=row['failure'],
        status_url=('/api/package_update_status' if api else '/package_preview') + '?request_id=' + row['id'],
        scope=candidate.get('scope', 'experimental-image-approval'))
    return result


def fence_restored_requests(connection, tables, now):
    """Caller holds EnvironmentState; pre-ticket backups need no new manifest field."""
    from sqlalchemy import inspect
    requests = tables['change_request']
    if inspect(connection).has_table(requests.name):
        connection.execute(update(requests).where(requests.c.state.in_(('queued', 'preparing', 'applying'))).values(
            state='failed', failure=refusal('restored request fenced'), fence=requests.c.fence + 1,
            claim_until=None, claim_owner=None, updated_at=now))
