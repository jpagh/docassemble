"""Finite admitted request-specific runtime continuation, not an impersonation API."""
from __future__ import annotations

import argparse
import json

from sqlalchemy import create_engine, event
from sqlalchemy.exc import DBAPIError

from docassemble.base.managed_preparation import PreparationError, digest
from docassemble.base.managed_requests import ManagedRequests, verify_context


# Reserved runtime exits: the trusted executor records these fixed classes.
TIMEOUT_EXITS = {'55P03': 81, '57014': 82}


def timeout_exit(error):
    if isinstance(error, DBAPIError):
        code = getattr(error.orig, 'pgcode', None)
        if code in TIMEOUT_EXITS:
            return TIMEOUT_EXITS[code]
        if code is None and 'timeout expired' in str(error.orig):
            return 83
    return None


def continuation_engine(url, connect_args=None):
    """Private engine only: constants cannot be disabled by caller/config."""
    # Preserve operator TLS/client options, but never their timeout override.
    engine = create_engine(url, connect_args=dict(connect_args or {}, connect_timeout=5))
    @event.listens_for(engine, 'begin')
    def transaction_bounds(connection):
        connection.exec_driver_sql('SET LOCAL lock_timeout = 10000')
        connection.exec_driver_sql('SET LOCAL statement_timeout = 30000')
    return engine


def continue_claim(service, claim, secret, api_permission):
    """Only this actor/candidate/request may use freshly constructed authority.

    Called under the runtime guardian singleton; no caller-supplied actor, digest
    or credential is accepted by the entry point. Audit remains human approval.
    """
    requests = ManagedRequests(service)
    authority_lost = False
    try:
        with service.engine.begin() as connection:
            environment = service._environment(connection)
            row = requests._row(connection, claim.request_id)
            context = verify_context(secret, row['authority_binding'])
            candidate = service._candidate(connection, row['candidate_id'])
            for field in ('actor_id', 'operation', 'kind', 'key', 'request_digest', 'candidate_id'):
                if context.get(field) != row[field]:
                    raise PreparationError('request authority binding invalid')
            if (context.get('request_id') != row['id'] or context.get('version') != 1 or
                    context.get('incarnation') != environment['snapshot'].get('cold_restore', {}).get('incarnation') or
                    candidate['requester_id'] != row['actor_id'] or candidate['operation'] != row['operation'] or
                    candidate['request_digest'] != row['request_digest'] or
                    context.get('inputs_digest') != digest({k: v for k, v in candidate['inputs'].items()
                                                            if k != 'material_stores'}) or
                    context.get('ownership_effects') != candidate['inputs']['ownership_effects'] or
                    context.get('pre_change_checkpoint') != candidate['inputs'].get('pre_change_checkpoint', False) or
                    context.get('restart') is not True or context.get('kind') != 'routine' or
                    candidate['result_digest'] != row['result_digest'] or
                    row['result_digest'] != digest({'inputs': candidate['inputs'], 'result': candidate['result']})):
                raise PreparationError('request authority binding invalid')
            requests.guard(connection, claim, row['actor_id'], row['candidate_id'], row['result_digest'], row['publication_key'])
        original_authorize = service.authorize

        def bound_authorize(connection, actor, operation, candidate):
            if operation != 'approve' or actor != row['actor_id'] or not candidate or candidate['id'] != row['candidate_id']:
                return False
            nonlocal authority_lost
            # Same current policy/account/admin/API requirements, but separate
            # ownership/material refusal from the narrow revoked-authority exception.
            authority_lost = not (api_permission(context['origin'], actor, 'manage_packages') and
                original_authorize(connection, actor, operation,
                    dict(candidate, operation='config')))
            if authority_lost:
                return False
            return original_authorize(connection, actor, operation, candidate)

        service.authorize = bound_authorize
        service.request_guard = lambda connection, actor, candidate, result, key: requests.guard(
            connection, claim, actor, candidate, result, key)
        service.request_result = lambda connection, publication: requests.associate(connection, claim, publication)
        try:
            service.approve(row['actor_id'], row['candidate_id'], row['result_digest'], row['publication_key'])
        finally:
            service.authorize = original_authorize
            del service.request_guard
            del service.request_result
    except PreparationError as error:
        requests.fail_claim(claim, str(error), authority_lost=authority_lost and str(error) == 'forbidden')
    except Exception as error:
        classified = timeout_exit(error)
        if classified is not None:
            return classified
        # Unknown SQL commit outcome stays applying. Recovery reads the stable
        # publication key after the prior guardian exited; never blindly retries.
        return


def live_api_permission(origin, actor, permission):
    if origin.get('mode') == 'browser':
        return True
    if origin.get('mode') != 'api' or not isinstance(origin.get('record'), str) or not origin['record'].startswith(
            'da:apikey:userid:' + actor + ':key:') or not origin['record'].endswith(':info'):
        return False
    from docassemble.base.managed_requests import api_record_constraints_allow
    from docassemble.webapp.daredis import r
    try:
        info = json.loads(r.get(origin['record']))
        limits = info.get('permissions', [])
        return api_record_constraints_allow(info, origin.get('ip'), origin.get('referer')) and (
            not limits or permission in limits)
    except Exception:
        return False


def apply_ready_request(request_id):
    from flask import current_app
    from .managed import preview_service, QualifiedPublication
    service = preview_service()
    if not isinstance(service, QualifiedPublication):
        raise PreparationError('approval unsupported until publication and executor qualification')
    # Do not mutate Flask-SQLAlchemy's shared HTTP engine settings.
    from docassemble.webapp.database import connect_args
    engine = continuation_engine(service.engine.url, connect_args())
    service.engine = engine
    try:
        requests = ManagedRequests(service)
        claim = requests.claim(request_id)
        if claim is not None:
            return continue_claim(service, claim, current_app.secret_key, live_api_permission)
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--once', action='store_true', required=True)
    parser.add_argument('--request-id', required=True)
    args = parser.parse_args()
    from .managed import validate_candidate_id
    validate_candidate_id(args.request_id)
    # Configuration/authority initialization only; server imports overlay hooks.
    from flask import Flask
    from docassemble.webapp.config import daconfig
    from docassemble.webapp.extensions import db
    from docassemble.webapp.flask_sql_config import init_app
    flaskapp = Flask(__name__)
    flaskapp.secret_key = daconfig.get('secretkey', '38ihfiFehfoU34mcq_4clirglw3g4o87')
    flaskapp.config.update(ALLOW_UPDATES=daconfig.get('allow updates', True),
                           DEVELOPER_CAN_INSTALL=daconfig.get('developer can install', True))
    init_app(flaskapp)
    db.init_app(flaskapp)
    try:
        with flaskapp.app_context():
            return apply_ready_request(args.request_id) or 0
    except DBAPIError as error:
        classified = timeout_exit(error)
        if classified is not None:
            return classified
        raise


if __name__ == '__main__':
    raise SystemExit(main())
