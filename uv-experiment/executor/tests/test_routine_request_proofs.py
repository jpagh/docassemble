"""Each re-scoped routine proof must use tracked submission/continuation.

Mutations substitute the old prepare/approve driver or a no-op continuation;
source assertions must discriminate each, never accept renamed old evidence.
Core/config/system and ticket-26 overlay proof boundaries remain separate.
"""
import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
PROOFS = ROOT / 'uv-experiment/preparation'
PROTOCOL = ['installation_proof', 'git_install_proof', 'registry_changes_image_proof',
            'core_upgrade_image_proof', 'historical_rollback_image_proof', 'direct_url_proof']
HTTP = ['image_bridge_proof', 'continuous_work_proof']


def require_tracked_driver(source, proof):
    tree = ast.parse(source)
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    if proof in PROTOCOL:
        assert any(isinstance(node.func, ast.Name) and node.func.id == 'submit_request' for node in calls)
        assert any(isinstance(node.func, ast.Name) and node.func.id == 'continue_request' for node in calls)
    else:
        assert "['request_id']" in source
        assert "'action': 'approve', 'candidate_id': candidate" not in source
        if proof == 'image_bridge_proof':
            assert "'--once', '--request-id', preview['request_id']" in source
            assert "approved['state'] == 'applying'" in source
        else:
            assert "['stop', 'durable-preparation']" in source
            assert "['start', 'durable-preparation']" in source
            assert 'ManagedRequests(installation).claim(request_id) is None' in source


@pytest.mark.parametrize('proof', PROTOCOL + HTTP)
@pytest.mark.parametrize('mutation', ['revert-submission', 'remove-continuation'])
def test_routine_source_named_proof_rejects_old_two_step_or_missing_continuation(proof, mutation):
    source = (PROOFS / (proof + '.py')).read_text()
    require_tracked_driver(source, proof)
    if proof in PROTOCOL:
        old = 'submit_request(' if mutation == 'revert-submission' else 'continue_request('
        changed = source.replace(old, 'old_two_step(')
    elif proof == 'image_bridge_proof':
        changed = source.replace("['request_id']", "['candidate_id']") if mutation == 'revert-submission' else source.replace(
            "'--once', '--request-id'", "'--once', '--candidate-id'")
    else:
        changed = source.replace("['request_id']", "['candidate_id']") if mutation == 'revert-submission' else source.replace(
            'ManagedRequests(installation).claim(request_id) is None', 'True')
    assert changed != source
    with pytest.raises(AssertionError):
        require_tracked_driver(changed, proof)


@pytest.mark.parametrize('state,identity,accepted', [
    ('applying', 'request', True), ('applied', 'request', True),
    ('queued', 'request', False), ('preparing', 'request', False),
    ('pending_approval', 'request', False), ('failed', 'request', False),
    ('applying', 'wrong-request', False), ('applied', 'wrong-request', False),
])
def test_continue_request_accepts_only_exact_published_request_states(monkeypatch, state, identity, accepted):
    from types import SimpleNamespace
    from playground_overlay_fixture import load
    helper = load('request_proof_regression', PROOFS / 'request_proof.py')
    published = dict(request_id=identity, state=state, result_digest='digest', attempt_id='attempt',
                     revision_id='revision', publication='published', approval_supported=False)
    claims = iter([SimpleNamespace(request_id='request'), None])
    discoveries = iter([['request'], []])
    requests = SimpleNamespace(discover=lambda: next(discoveries), claim=lambda _: next(claims),
                               status=lambda *_: published)
    monkeypatch.setattr(helper, 'ManagedRequests', lambda _: requests)
    runtime = SimpleNamespace(continue_claim=lambda *_: None, live_api_permission=lambda *_: True)
    monkeypatch.setattr(helper.importlib.util, 'module_from_spec', lambda _: runtime)
    monkeypatch.setattr(helper.importlib.util, 'spec_from_file_location', lambda *_:
                        SimpleNamespace(loader=SimpleNamespace(exec_module=lambda _: None)))
    if accepted:
        assert helper.continue_request(object(), 'actor', 'request') == published
    else:
        with pytest.raises(AssertionError):
            helper.continue_request(object(), 'actor', 'request')


def test_approval_proof_inventory_has_unchanged_privileged_and_internal_boundaries():
    for proof, literal in {
        'legacy_adoption_image_proof': "'approver_id' not in publication",
        'image_migration_proof': "'approver_id' not in snapshot['publication']",
        'config_publication_proof': '.approve(',
        'recovery_repair_proof': 'ready-review',
        'checkpoint_restore_proof': "operation='upgrade'",
        'poller_proof': 'not status[',
        'cache_proof': 'approval.json',
    }.items():
        assert literal in (PROOFS / (proof + '.py')).read_text()
    core = (PROOFS / 'core_upgrade_image_proof.py').read_text()
    rollback = (PROOFS / 'historical_rollback_image_proof.py').read_text()
    assert "operation='upgrade'" in core and "publisher.approve('1', candidate, preview['result_digest'], 'approve-'" in core
    assert "operation='rollback'" in rollback and 'acknowledge_database_unchanged=True' in rollback
