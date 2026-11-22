"""Source-named request bindings and the published-versus-applied wire contract."""
import ast
from pathlib import Path

import pytest

from docassemble.base.managed_preparation import PreparationError
from docassemble.base.managed_requests import envelope, sign_context, verify_context

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize('state', ['queued', 'preparing', 'applying', 'applied', 'failed', 'pending_approval'])
def test_request_envelope_published_is_not_applied(state):
    published = state in ('applying', 'applied')
    row = dict(id='request', candidate_id='candidate', operation='add', state=state,
               revision_id='revision' if published else None, attempt_id='attempt' if published else None,
               result_digest='digest', outcome='applied-normal' if state == 'applied' else None, failure=None)
    candidate = dict(state='published' if published else 'ready', approval_supported=True,
                     checkpoint=dict(requested=False, adds_maintenance_time=False, duration_seconds=None,
                         retention='operator-pruned-no-auto-deletion', restore='operator-executor-only',
                         external_side_effects_undone=False))
    output = envelope(row, candidate, {'installation': 'pending'} if published else {}, api=True)
    assert output['state'] == state
    assert output['id'] == output['candidate_id'] == 'candidate'
    assert output['request_id'] != output['id']
    assert output['terminal'] == (state in ('applied', 'failed', 'pending_approval'))
    assert output['approval_supported'] == (state == 'pending_approval')
    assert output['checkpoint']['requested'] is False and output['checkpoint']['result'] is None
    assert set(output) == {'request_id', 'parent_request_id', 'id', 'candidate_id', 'operation', 'state',
        'candidate_state', 'revision_id', 'desired_revision_id', 'attempt_id', 'attempt_phase', 'result_digest',
        'publication', 'installation_requested', 'installation', 'terminal', 'terminal_outcome',
        'approval_supported', 'retry_supported', 'stale', 'ready_at', 'expires_at', 'preview', 'intent_change',
        'warnings', 'runtime', 'verified_running_revision_id', 'config_drift', 'restart', 'checkpoint',
        'failure', 'status_url', 'scope'}


@pytest.mark.parametrize('field', ['actor_id', 'candidate_id', 'request_id', 'operation', 'key', 'request_digest'])
def test_request_hmac_catches_misbinding(field):
    context = {name: name for name in ('actor_id', 'candidate_id', 'request_id', 'operation', 'key', 'request_digest')}
    binding = sign_context('secret', context)
    assert verify_context('secret', binding) == context
    binding['context'][field] = 'another-value'
    with pytest.raises(PreparationError, match='request authority binding invalid'):
        verify_context('secret', binding)


def test_shared_request_module_has_no_runtime_or_executor_imports():
    source = ROOT / 'docassemble_base/docassemble/base/managed_requests.py'
    for node in ast.walk(ast.parse(source.read_text())):
        if isinstance(node, ast.ImportFrom):
            assert not (node.module or '').startswith(('flask', 'docassemble.webapp', 'docassemble_executor'))
        elif isinstance(node, ast.Import):
            assert not any(alias.name.startswith(('flask', 'docassemble.webapp', 'docassemble_executor')) for alias in node.names)


def test_request_failure_diagnostics_are_fixed_not_builder_exception_text():
    from docassemble.base.managed_requests import preparation_refusal
    assert preparation_refusal(PreparationError('direct URL content changed; explicit Update required')) == (
        'direct URL content changed; explicit Update required')
    assert preparation_refusal(RuntimeError('SECRET SQL bundle path')) == 'preparation-failed'
    assert preparation_refusal(PreparationError('SECRET source')) == 'preparation-failed'


@pytest.mark.parametrize('installation,restart', [('pending', 'pending'), ('in-progress', 'in_progress'), ('not-verified', 'unknown')])
def test_request_restart_never_claims_completion_at_publication(installation, restart):
    row = dict(id='request', candidate_id='candidate', operation='add', state='applying',
               revision_id='revision', attempt_id='attempt', result_digest='digest', outcome=None, failure=None)
    observed = envelope(row, {'state': 'published'}, {'installation': installation})
    assert observed['restart']['state'] == restart
    assert observed['terminal'] is False and observed['state'] == 'applying'
