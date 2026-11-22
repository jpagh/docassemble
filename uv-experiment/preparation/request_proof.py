"""Tracked proof commands use the production continuation, never a test approver.

Only standalone protocol proofs use the fixed fixture secret. Image browser/API
proofs launch the admitted production entry point with live config/SQL/Redis.
"""
import importlib.util
import os
from pathlib import Path

from sqlalchemy import select

from docassemble.base.managed_publication import Publication
from docassemble.base.managed_requests import ManagedRequests

SECRET = 'disposable-request-proof-secret'


def submit_request(service, actor, declaration, key, **options):
    requests = ManagedRequests(service)
    request_id = requests.submit(actor, declaration, key, secret=SECRET,
                                 origin={'mode': 'browser'}, **options)
    status = requests.status(actor, request_id)
    assert status['request_id'] == request_id and status['candidate_id'] == status['id']
    assert status['state'] == 'queued' and status['attempt_id'] is None and status['revision_id'] is None
    return request_id, status['candidate_id']


def retained_artifact_diagnostics(service, candidate_id):
    """Read-only proof counts distinguish identity/usability from root matching.

    Never return candidate IDs, digests, paths, source names or SQL service rows.
    These diagnostics are an assertion detail, not an HTTP response field.
    """
    tables = getattr(service, 'tables', {})
    if not candidate_id or 'candidate' not in tables:
        return []
    candidates, material = tables['candidate'], tables['candidate_material']
    with service.engine.connect() as connection:
        candidate = connection.execute(select(candidates).where(
            candidates.c.id == candidate_id)).mappings().one()
        sources = (candidate['result'] or {}).get('direct_sources', {})
        if not sources:
            return []
        rows = connection.execute(select(material).where(
            material.c.candidate_id == candidate_id, material.c.deleted.is_(False))).mappings().all()
        retained = [row for row in rows if row['usable']]
        worker = os.environ.get('DA_EXECUTOR_ARTIFACT_ROOT')
        counts = []
        for source in sources.values():
            reference = source['digest']
            any_candidate_has_digest = connection.scalar(select(material.c.id).where(
                material.c.path.endswith('/' + reference), material.c.deleted.is_(False)).limit(1)) is not None
            counts.append({
                'candidate_rows': len(rows),
                'retained_rows': len(retained),
                'candidate_digest_rows': sum(row['path'].endswith('/' + reference) for row in rows),
                'matching_rows': sum(Publication._artifact_material_matches(candidate, row, reference) for row in retained),
                'any_candidate_has_digest': any_candidate_has_digest,
                'worker_root_matches': (any(row['path'] == str(Path(worker) / reference) for row in retained)
                                        if worker else None),
            })
        return counts


def continue_request(service, actor, request_id):
    requests = ManagedRequests(service)
    requests.discover()
    claim = requests.claim(request_id)
    assert claim is not None, 'tracked routine must have one ready continuation'
    path = Path(__file__).resolve().parents[2] / 'docassemble_webapp/docassemble/webapp/packages/managed_requests.py'
    spec = importlib.util.spec_from_file_location('proof_request_runtime', path)
    runtime = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(runtime)
    runtime.continue_claim(service, claim, SECRET, runtime.live_api_permission)
    published = requests.status(actor, request_id)
    assert published['request_id'] == request_id and published['state'] in ('applying', 'applied'), (
        'unexpected tracked request state: state=' + repr(published.get('state'))
        + ' id_matches=' + repr(published.get('request_id') == request_id)
        + ' publication=' + repr(published.get('publication'))
        + ' reason=' + repr(published.get('failure_reason') or published.get('error'))
        + ' failure=' + repr(published.get('failure')) + ' phase=' + repr(published.get('attempt_phase'))
        + ' keys=' + repr(sorted(published))
        + ' retained_artifacts=' + repr(retained_artifact_diagnostics(service, published.get('candidate_id'))))
    assert published['result_digest'] and published['attempt_id'] and published['revision_id']
    assert published['publication'] == 'published' and not published['approval_supported']
    assert requests.discover() == [] and requests.claim(request_id) is None
    return published
