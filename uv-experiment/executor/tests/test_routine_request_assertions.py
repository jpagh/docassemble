"""Execute re-scoped proof assertions against valid and falsified audit evidence.

Each mutation changes one meaningful identity/state/gate, not the assertion's
spelling. Image qualification still must execute the full proofs afterwards.
"""
import ast
import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

PROOFS = Path(__file__).resolve().parents[2] / 'preparation'


def check(proof, fragment, namespace):
    tree = ast.parse((PROOFS / (proof + '.py')).read_text())
    node = next(node for node in ast.walk(tree) if isinstance(node, ast.Assert) and
                fragment in ast.unparse(node.test))
    exec(compile(ast.fix_missing_locations(ast.Module(body=[ast.Assert(test=node.test)], type_ignores=[])),  '<' + proof + ':' + str(node.lineno) + '>', 'exec'), namespace)


CASES = [
    ('request_proof', "status['request_id'] == request_id", 'status', 'request_id', 'different'),
    ('request_proof', "status['request_id'] == request_id", 'status', 'candidate_id', 'different'),
    ('request_proof', "status['state'] == 'queued'", 'status', 'state', 'published'),
    ('request_proof', "status['state'] == 'queued'", 'status', 'attempt_id', 'early-attempt'),
    ('request_proof', "status['state'] == 'queued'", 'status', 'revision_id', 'early-revision'),
    ('request_proof', "published['request_id'] == request_id", 'published', 'request_id', 'different'),
    ('request_proof', "published['request_id'] == request_id", 'published', 'state', 'pending_approval'),
    ('request_proof', "published['result_digest'] and", 'published', 'result_digest', None),
    ('request_proof', "published['result_digest'] and", 'published', 'attempt_id', None),
    ('request_proof', "published['result_digest'] and", 'published', 'revision_id', None),
    ('request_proof', "published['publication'] == 'published'", 'published', 'publication', None),
    ('request_proof', "published['publication'] == 'published'", 'published', 'approval_supported', True),
    ('git_install_proof', "published['result_digest'] == status", 'published', 'result_digest', 'wrong-digest'),
    ('registry_changes_image_proof', "conflict['state'] == 'failed'", 'conflict', 'state', 'pending_approval'),
    ('registry_changes_image_proof', "conflict['state'] == 'failed'", 'conflict', 'attempt_id', 'mutated-attempt'),
    ('registry_changes_image_proof', "conflict['state'] == 'failed'", 'conflict', 'revision_id', 'mutated-revision'),
    ('registry_changes_image_proof', "failed_request_status['state'] == 'failed'", 'failed_request_status', 'state', 'pending_approval'),
    ('registry_changes_image_proof', "failed_request_status['state'] == 'failed'", 'failed_request_status', 'attempt_id', 'wrong-attempt'),
    ('registry_changes_image_proof', "failed_request_status['revision_id'] == published", 'failed_request_status', 'revision_id', None),
    ('image_bridge_proof', "approved['request_id'] == preview", 'approved', 'request_id', 'wrong-request'),
    ('image_bridge_proof', "approved['request_id'] == preview", 'approved', 'result_digest', 'wrong-plan'),
    ('continuous_work_proof', "observed['request_id'] == request_id", 'observed', 'request_id', 'wrong-request'),
    ('continuous_work_proof', "observed['request_id'] == request_id", 'observed', 'candidate_id', 'wrong-candidate'),
    ('continuous_work_proof', "terminal['state'] == 'applied'", 'terminal', 'state', 'applying'),
    ('continuous_work_proof', "terminal['state'] == 'applied'", 'terminal', 'terminal_outcome', 'materialized-stopped'),
    ('continuous_work_proof', "terminal['attempt_id'] == approved", 'terminal', 'attempt_id', 'wrong-attempt'),
    ('continuous_work_proof', "terminal['attempt_id'] == approved", 'terminal', 'revision_id', 'wrong-revision'),
    ('direct_url_proof', "published['preview']['direct_sources']", 'published', 'preview', {'direct_sources': {'zipexample': {'digest': 'wrong-material'}}}),
    ('direct_url_proof', "snapshot['publication']['result_digest']", 'snapshot', 'publication', {'result_digest': 'wrong-plan'}),
]


@pytest.mark.parametrize('proof,fragment,record,field,value', CASES)
def test_source_named_one_request_assertion_catches_falsified_evidence(proof, fragment, record, field, value):
    public = dict(request_id='request', candidate_id='candidate', id='candidate', state='applying',
        result_digest='digest', revision_id='revision', attempt_id='attempt', publication='published', approval_supported=False)
    namespace = dict(code=200, request_id='request', candidate='candidate',
        status=dict(public, state='queued', revision_id=None, attempt_id=None),
        published=dict(public), approved=dict(public), preview=dict(public), observed=dict(public),
        conflict={'state': 'failed', 'revision_id': None, 'attempt_id': None},
        failed_request_status=dict(public, state='failed'),
        terminal=dict(public, state='applied', terminal_outcome='applied-normal'),
        snapshot={'publication': {'result_digest': 'digest'}}, material=b'actual material', hashlib=hashlib)
    if proof == 'git_install_proof':
        namespace['status']['result_digest'] = 'digest'
    if proof == 'direct_url_proof':
        namespace['published']['preview'] = {'direct_sources': {'zipexample': {'digest': hashlib.sha256(b'actual material').hexdigest()}}}
    check(proof, fragment, namespace)
    namespace[record][field] = value
    with pytest.raises(AssertionError):
        check(proof, fragment, namespace)


@pytest.mark.parametrize('relaunch', [True, False])
def test_shared_continuation_assertion_catches_double_discovery_or_claim(relaunch):
    namespace = {'request_id': 'request', 'requests': SimpleNamespace(discover=lambda: [], claim=lambda _: None)}
    check('request_proof', 'requests.discover() == []', namespace)
    namespace['requests'] = SimpleNamespace(discover=lambda: ['request'] if relaunch else [], claim=lambda _: None if relaunch else 'second-claim')
    with pytest.raises(AssertionError):
        check('request_proof', 'requests.discover() == []', namespace)


@pytest.mark.parametrize('field,value', [('state', 'queued'), ('failure', {'error': 'other'}), ('attempt_id', 'late'), ('revision_id', 'late'), ('fence', 0)])
def test_checkpoint_restore_separate_copied_routine_assertion_catches_replay(field, value):
    namespace = {'routine': {'state': 'failed', 'failure': {'error': 'restored request fenced'},
                             'attempt_id': None, 'revision_id': None, 'fence': 1}}
    fragment = "routine['state'] == 'failed'" if field in ('state', 'failure') else "routine['attempt_id'] is None"
    check('checkpoint_restore_proof', fragment, namespace)
    namespace['routine'][field] = value
    with pytest.raises(AssertionError):
        check('checkpoint_restore_proof', fragment, namespace)
