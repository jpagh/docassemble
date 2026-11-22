"""Source-named Playground default-image, upload diagnostics and one-step control."""
import ast
import json
import re
import subprocess
from types import SimpleNamespace

import pytest
from playground_overlay_fixture import ROOT, load

PROOF = ROOT / 'uv-experiment/preparation/playground_install_proof.py'
RUNNER = ROOT / 'uv-experiment/run-playground-install-proof.py'


def diagnostics():
    tree = ast.parse(PROOF.read_text())
    functions = [node for node in tree.body if isinstance(node, ast.FunctionDef) and
                 node.name in ('redacted_body', 'require_upload_response')]
    namespace = {'json': json, 're': re}
    exec(compile(ast.Module(body=functions, type_ignores=[]), str(PROOF), 'exec'), namespace)
    return SimpleNamespace(**namespace)


@pytest.mark.parametrize('payload', [
    '{"code":"playground_install_failed","detail":"/private/site csrf=TOKEN key=SECRET cookie=COOKIE"}',
    '<div role="alert"><strong>playground_unsupported_payload</strong> /private/site TOKEN SECRET COOKIE</div>',
    '<input name="csrf_token" value="TOKEN"><script>const secret="SECRET";</script>',
    '{"code":"TOKEN","message":"SECRET","path":"/private/site","cookie":"COOKIE"}',
    '{"code":[],"message":"SECRET"}',
])
def test_playground_upload_failure_diagnostic_preserves_status_not_secrets(payload):
    helper = diagnostics()
    with pytest.raises(AssertionError) as error:
        helper.require_upload_response('install', '/playgroundpackages', (409, payload))
    message = str(error.value)
    assert 'install' in message and '/playgroundpackages' in message and '409' in message
    assert not any(secret in message for secret in ('TOKEN', 'SECRET', 'COOKIE', '/private/site'))
    if 'playground_install_failed' in payload:
        assert 'playground_install_failed' in message
    if 'playground_unsupported_payload' in payload:
        assert 'playground_unsupported_payload' in message
    assert helper.require_upload_response('install', '/playgroundpackages', (200, payload)) is None


@pytest.mark.parametrize('failed_upload', [False, True])
def test_playground_runner_exercises_image_default_and_explicit_enabled_stages(tmp_path, monkeypatch, failed_upload):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment'))
    runner = load('playground_runner_regression', RUNNER)
    monkeypatch.setenv('PROOF_EVIDENCE_DIR', str(tmp_path))
    commands = []
    restarted = False
    from test_playground_control_resumption import boot
    image_id = 'sha256:' + 'e' * 64
    def run(argv, **kwargs):
        nonlocal restarted
        assert 0 < kwargs['timeout'] <= 600
        commands.append(argv)
        failed = failed_upload and argv[-1] == 'install' and argv[:2] == ['docker', 'exec']
        output = 'b' * 64 if argv[:2] in (['docker', 'run'], ['docker', 'inspect']) else ''
        if argv[:3] == ['docker', 'image', 'inspect']:
            output = json.dumps([{'Id': image_id}])
        if argv[:2] == ['docker', 'inspect'] and '--format' not in argv:
            output = json.dumps([{'Id': 'b' * 64, 'Image': image_id, 'Name': '/' + runner.NAMES[4],
                'HostConfig': {'RestartPolicy': {'Name': 'no', 'MaximumRetryCount': 0}}, 'RestartCount': 0,
                'State': {'Running': True, 'Pid': 222 if restarted else 111, 'StartedAt': 'second' if restarted else 'first'}}])
        if argv[:3] == ['docker', 'restart', 'b' * 64]: restarted = True
        if argv[:3] == ['docker', 'exec', '-i'] and argv[-1] != 'preflight':
            data = json.loads(kwargs['input']); action = data['action']
            if action == 'inspect':
                value = {'boot': boot('200' if restarted else '100'), 'python': runner.PYTHON,
                         'producer_sources': runner.producer_source_manifest(ROOT / 'uv-experiment/preparation')}
            elif action == 'arm': value = {'boot': boot(), 'nonce': 'f' * 64, 'authorization_sha256': 'a' * 64}
            elif action == 'provision': value = {'provisioned': True}
            elif action == 'revoke': value = {'revoked': True, 'unlinked': True, 'credential_created': True}
            elif action == 'event': value = {'boot': boot('200'), 'binding': data['binding'], 'image_id': image_id.removeprefix('sha256:'),
                'nonce': 'f' * 64, 'authorization_sha256': 'a' * 64, 'event_sha256': 'c' * 64}
            output = runner.canonical(value).decode()
        if 'tar' in argv:
            import io
            import tarfile
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode='w'): pass
            assert '--exclude=terminal-credential.json' in argv and kwargs['text'] is False
            return subprocess.CompletedProcess(argv, 0, archive.getvalue(), b'')
        return subprocess.CompletedProcess(argv, 1 if failed else 0, output,
            'install /playgroundpackages 409 playground_unsupported_payload [redacted]' if failed else '')
    # Execute only command construction and evidence IO; no Docker subprocess.
    monkeypatch.setattr(runner.subprocess, 'run', run)
    monkeypatch.setattr(runner, 'wait_for_boot', lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, 'copy_control_zip', lambda *args: 'd' * 64)
    monkeypatch.setattr(runner, 'capture_boot_diagnostics', lambda *args: None)
    if failed_upload:
        with pytest.raises(RuntimeError, match='stage=install: command refused'):
            runner.main()
        assert 'playground_unsupported_payload' in (tmp_path / 'install.log').read_text()
    else:
        runner.main()
    assert 'DA_PLAYGROUND_OVERLAY_ENABLED=false' in (ROOT / 'uv-experiment/fixture/Dockerfile').read_text()
    starts = [argv for argv in commands if argv[:2] == ['docker', 'run']]
    assert len(starts) == (4 if failed_upload else 6)
    for argv in starts[:4]:
        assert not any(value.startswith(('DA_QUALIFIED_IMAGE_BASELINE=', 'DA_DURABLE_WORK_STORE=')) for value in argv)
    setups = [argv for argv in commands if argv[-1] == 'setup']
    assert not any(argv[2] in runner.NAMES[:4] for argv in setups)
    assert not any(value.startswith('DA_PLAYGROUND_OVERLAY_ENABLED=') for value in starts[0])
    assert 'DA_PLAYGROUND_SITE=/var/lib/docassemble/playground-site' in starts[0]
    for argv in starts[1:4]:
        assert 'DA_PLAYGROUND_OVERLAY_ENABLED=true' in argv
    assert 'DA_PLAYGROUND_SITE=' in starts[1]
    assert 'DA_PLAYGROUND_SITE=/usr/share/docassemble/managed-runtime3.14' in starts[2]
    assert 'DA_PLAYGROUND_SITE=/var/lib/docassemble/playground-site' in starts[3]
    if not failed_upload:
        normal = starts[3][starts[3].index('--name') + 1]
        assert ['docker', 'restart', normal] in commands
        assert any(argv[2] == 'b' * 64 and argv[-1] == 'control' for argv in commands)
        assert any(argv[2] == 'b' * 64 and argv[-1] == 'control-restart' for argv in commands)
        assert any(argv[2] == runner.NAMES[5] and argv[-1] == 'fence' for argv in commands)
        disabled = next(index for index, argv in enumerate(commands) if argv[2:3] == [runner.NAMES[5]] and argv[-1] == 'qualified-disabled')
        fence_restart = commands.index(['docker', 'restart', runner.NAMES[5]])
        assert disabled < fence_restart
        control_start = next(argv for argv in starts if runner.NAMES[4] in argv)
        assert 'DA_PLAYGROUND_OVERLAY_ENABLED=true' in control_start
        assert 'DA_DURABLE_WORK_STORE=/var/lib/docassemble-build/qualified-retained' in control_start


def require_one_step_control(source):
    tree = ast.parse(source)
    control = next(node for node in ast.walk(tree) if isinstance(node, ast.If) and
                   ast.unparse(node.test) == "stage == 'control'" and
                   any(isinstance(child, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'submitted'
                       for target in child.targets) for child in node.body))
    checkpoint = next(node for node in ast.walk(tree) if isinstance(node, ast.If) and ast.unparse(node.test) == "stage == 'control-checkpoint'")
    block = ast.unparse(control) + ast.unparse(checkpoint)
    assert "'action': 'approve'" not in block
    for literal in (
        "submitted['request_id']", "not submitted['approval_supported']", "'--request-id', request_id",
        "applied['request_id'] == request_id", "applied['candidate_id'] == candidate",
        "applied['state'] == 'applied'", "applied['terminal_outcome'] == 'applied-normal'",
        "not applied['approval_supported']", "applied['publication'] == 'published'",
        "applied[identity] == published[identity]",
        "change['actor_id'] == revision['publication']['approver_id'] == attempt['actor_id'] == '1'",
        "revision['publication']['result_digest'] == applied['result_digest']",
        "hashlib.sha256(archive.read_bytes()).hexdigest() == original",
        "install_qualified_overlay(paths, engine, prefix, service, request, key)",
        "assert_qualified_overlay_isolated(paths, overlay_catalog, expected['published_bundle'])",
        "assert_qualified_overlay_surface(request)",
    ):
        assert literal in block


@pytest.mark.parametrize('fragment,record,field,value', [
    ("applied['state'] == 'applied'", 'applied', 'state', 'applying'),
    ("applied['state'] == 'applied'", 'applied', 'state', 'pending_approval'),
    ("applied['state'] == 'applied'", 'applied', 'terminal_outcome', 'failed-stopped'),
    ("applied['request_id'] == request_id", 'applied', 'request_id', 'wrong-request'),
    ("applied['request_id'] == request_id", 'applied', 'candidate_id', 'wrong-candidate'),
    ("not applied['approval_supported']", 'applied', 'approval_supported', True),
    ("not applied['approval_supported']", 'applied', 'publication', None),
    ("change['actor_id'] == revision", 'change', 'actor_id', 'anonymous'),
    ("change['actor_id'] == revision", 'publication', 'approver_id', 'anonymous'),
    ("change['actor_id'] == revision", 'attempt', 'actor_id', 'anonymous'),
    ("revision['publication']['result_digest']", 'publication', 'result_digest', 'wrong-lock'),
])
def test_playground_control_assertions_reject_falsified_terminal_identity_or_actor(fragment, record, field, value):
    from test_routine_request_assertions import check
    applied = dict(request_id='request', candidate_id='candidate', state='applied',
                   terminal_outcome='applied-normal', approval_supported=False, publication='published', result_digest='digest')
    publication = dict(approver_id='1', result_digest='digest')
    namespace = dict(code=200, request_id='request', candidate='candidate', applied=applied,
        change={'actor_id': '1'}, revision={'publication': publication}, attempt={'actor_id': '1'})
    check('playground_install_proof', fragment, namespace)
    (publication if record == 'publication' else namespace[record])[field] = value
    with pytest.raises(AssertionError):
        check('playground_install_proof', fragment, namespace)


@pytest.mark.parametrize('literal', [
    "applied['state'] == 'applied'", "applied['request_id'] == request_id",
    "not applied['approval_supported']", "applied[identity] == published[identity]",
    "revision['publication']['approver_id']", "'--request-id', request_id",
    "hashlib.sha256(archive.read_bytes()).hexdigest() == original",
    "install_qualified_overlay(paths, engine, prefix, service, request, key)",
    "assert_qualified_overlay_isolated(paths, overlay_catalog, expected['published_bundle'])",
    "assert_qualified_overlay_surface(request)",
])
def test_playground_managed_control_rejects_missing_one_step_identity_attribution_or_substance(literal):
    source = PROOF.read_text()
    require_one_step_control(source)
    if literal.startswith('install_qualified_overlay('):
        changed = source.replace('overlay_catalog = ' + literal, 'overlay_catalog = None')
    elif literal.startswith('assert_qualified_overlay_'):
        changed = re.sub(r'(?m)^( +)' + re.escape(literal) + r'$' , r'\1True', source)
    else:
        changed = source.replace(literal, 'True')
    assert changed != source
    with pytest.raises(AssertionError):
        require_one_step_control(changed)


def require_receipt_restart(proof_source, runner_source):
    tree = ast.parse(proof_source)
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'main')
    branch = next(node for node in main.body if isinstance(node, ast.If) and
                  ast.unparse(node.test) == "stage in ('control-checkpoint', 'control-restart')")
    restart = ast.unparse(ast.Module(body=[node for node in branch.body if not isinstance(node, ast.If)], type_ignores=[]))
    assert restart.count('restart_reader.readback(') == 2
    assert 'live_reader' not in restart and '.event' not in restart
    assert 'assert_qualified_overlay_isolated' in restart and 'assert_qualified_overlay_surface' in restart
    assert "fresh_status['reconciliation']" in restart
    assert 'fresh_applied[field] == applied[field]' in restart
    execute = ast.unparse(next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'execute'))
    assert 'ControlLiveReader(' not in execute and 'ControlRestartReader(' in execute
    assert execute.index('restart_reader.continuity()') < execute.index('assert_control_audit(') < execute.index('handoff.complete(')
    runner_tree = ast.parse(runner_source)
    restart = ast.unparse(next(node for node in runner_tree.body if isinstance(node, ast.FunctionDef) and node.name == 'restart_control'))
    assert 'fixed_operation(' not in restart
    for operation in ('arm', 'provision', 'event'):
        assert repr(operation) not in restart
    assert 'DA_CAPTURE_CONTROL_RESUMPTION' not in runner_source
    assert 'control-restart-binding.json' in restart and "'preflight'" in restart


def test_playground_restart_uses_two_receipt_cuts_not_first_event_or_capture_activation():
    require_receipt_restart(PROOF.read_text(), RUNNER.read_text())
    # The saved pre-edit AST is the failing-before source, not a hand-built mutant.
    from playground_control_event_wip_fixture import EVENT_PROOF_BRANCH
    changed = PROOF.read_text()
    tree = ast.parse(changed)
    branch = next(node for node in ast.walk(tree) if isinstance(node, ast.If) and
                  ast.unparse(node.test) == "stage in ('control-checkpoint', 'control-restart')")
    lines = changed.splitlines(keepends=True)
    old_source = ''.join(lines[:branch.lineno - 1]) + '\n'.join('    ' + line for line in EVENT_PROOF_BRANCH.splitlines()) + '\n' + ''.join(lines[branch.end_lineno:])
    with pytest.raises(AssertionError):
        require_receipt_restart(old_source, RUNNER.read_text())


@pytest.mark.parametrize('callback', ['outer-checks', 'handoff-commit'])
def test_playground_restart_surface_callback_uses_remaining_deadline_and_refuses_expiry(monkeypatch, callback):
    from test_playground_proof_timing import proof_functions
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_restart as restart
    reader = object.__new__(restart.ControlRestartReader)
    reader.deadline = 100.0
    clock = SimpleNamespace(now=99.75)
    monkeypatch.setattr(restart.time, 'monotonic', lambda: clock.now)
    calls = []
    responses = {
        '/packagestatic/docassemble.Qualified26/test.txt': (200, 'qualified scratch resource'),
        '/interview?i=docassemble.Qualified26:test.yml': (200, ''),
        '/health_check?ready=1': (200, ''),
        '/status.json': (200, '{"normal_ready": true}'),
    }
    def request(path, *, timeout=125):
        calls.append((path, timeout))
        clock.now += 0.05
        return responses[path]
    reader.request = request
    namespace = proof_functions({'assert_qualified_overlay_surface', 'health'}, json=json)
    namespace.update(restart_reader=reader, request=request, paths=None, overlay_catalog={},
                     expected={'published_bundle': {}}, assert_qualified_overlay_isolated=lambda *args: None)
    tree = ast.parse(PROOF.read_text())
    if callback == 'outer-checks':
        main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'main')
        outer = next(node for node in ast.walk(main) if isinstance(node, ast.FunctionDef) and node.name == 'outer_checks')
        exec(compile(ast.Module(body=[outer], type_ignores=[]), str(PROOF), 'exec'), namespace)
        surface_callback = namespace['outer_checks']
    else:
        execute = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'execute')
        surface = next(node for node in ast.walk(execute) if isinstance(node, ast.Expr) and
                       isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) and
                       node.value.func.id == 'assert_qualified_overlay_surface')
        code = compile(ast.Module(body=[surface], type_ignores=[]), str(PROOF), 'exec')
        surface_callback = lambda: exec(code, namespace)
    surface_callback()
    assert [path for path, _ in calls] == list(responses)
    assert [timeout for _, timeout in calls] == pytest.approx([0.25, 0.20, 0.15, 0.10])
    # The millisecond floor never enlarges an explicit smaller caller timeout.
    for remaining, requested, expected_timeout in ((0.25, 0.01, 0.01), (0.0005, 125, 0.001),
                                                   (0.0005, 0.0002, 0.0002)):
        clock.now = reader.deadline - remaining
        reader.bounded_request('/health_check?ready=1', timeout=requested)
        assert calls[-1][1] == pytest.approx(expected_timeout)
    # A callback that runs out of budget between surface requests must stop too.
    calls.clear()
    clock.now = reader.deadline - 0.025
    with pytest.raises(AssertionError, match='restart HTTP deadline'):
        surface_callback()
    assert len(calls) == 1 and calls[0][1] == pytest.approx(0.025)
    for now in (reader.deadline, reader.deadline + 0.001):
        clock.now = now
        before = list(calls)
        with pytest.raises(AssertionError, match='restart HTTP deadline'):
            surface_callback()
        assert calls == before


@pytest.fixture
def restart_role_convergence(monkeypatch, tmp_path):
    """Synthetic observations exercise real shared and restart predicates."""
    from copy import deepcopy
    from types import MethodType
    from docassemble_executor.roles import INFRASTRUCTURE_ROLES, RUNTIME_ROLES
    from test_playground_control_resumption import boot
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_resumption as resumption
    shared_authority = resumption.authority
    tree = ast.parse(PROOF.with_name('playground_control_restart.py').read_text())
    reader_class = next(node for node in tree.body if isinstance(node, ast.ClassDef) and
                        node.name == 'ControlRestartReader')
    methods = [node for node in reader_class.body if isinstance(node, ast.FunctionDef) and
               node.name in ('_cut', '_validate_cut', '_validate_projection')]
    anchor = {name: [[str(123 + index), '200']]
              for index, name in enumerate(INFRASTRUCTURE_ROLES + RUNTIME_ROLES)}
    stale = {name: [[str(122 + index), '199']] for index, name in enumerate(anchor)}
    admission = {'mode': 'open', 'detail': 'verified service', 'consumers': True}
    publication = {'host_id': 'host', 'host_generation': 2, 'attempt_id': 'attempt',
        'desired_revision_id': 'revision', 'verified_running_revision_id': 'revision',
        'runtime_kind': 'normal', 'runtime_generation': 4, 'installation': 'verified-running',
        'normal_ready': True, 'active': False, 'failure': None, 'attempt_phase': 'succeeded',
        'recovery_available': False, 'diverged': False}
    def status(roles):
        return dict(deepcopy(publication), role_processes=deepcopy(roles),
            role_health=[{'name': name, 'ok': True} for name in roles],
            publication=deepcopy(publication), reconciliation='resumed-normal',
            local_receipt_bound=True, local_applied_revision_id='revision', local_attempt_id='attempt',
            mode='normal', runtime_state='locked', locked_converged=True, journal_phase='verified',
            desired_revision='revision', applied_revision='revision', verified_running_revision='revision',
            controller_alive=True, admission=deepcopy(admission))
    original = {name: None for name in resumption.AUTHORITY_FIELDS}
    original.update(applied=dict(zip(shared_authority.IDENTITIES,
        ('request', 'candidate', 'digest', 'attempt', 'revision'))),
        claim={'host_id': 'host'}, environment={'runtime_generation': 2}, hosts=[],
        managed_audit_sha256=shared_authority.sha(b'original audit'))
    current = deepcopy(original)
    audit = b'original audit0\t--version\n'
    current.update(environment={'runtime_generation': 4},
        hosts=[{'id': 'host', 'generation': 2, 'observation': publication}],
        managed_audit_sha256=shared_authority.sha(audit))
    terminal = dict(original['applied'], state='applied', terminal_outcome='applied-normal',
        publication='published', approval_supported=False, failure=None, candidate_state='published',
        attempt_phase='reported-terminal', desired_revision_id='revision', verified_running_revision_id='revision')
    state = SimpleNamespace(now=100.0, anchor=anchor, stale=stale, status=status,
        initial_status=status(stale), local_statuses=[status(stale)], http_statuses=[status(stale)],
        live_roles=[anchor], local_reads=0, http_reads=0, role_reads=0,
        sleeps=[], requests=[], http_delay=0.0, local_delay=0.0, validated=[])
    def sleep(seconds):
        state.sleeps.append(seconds)
        state.now += seconds
    def private_read(path, *, modes):
        assert modes == (0o644,)
        if path.name == 'admission.json':
            return json.dumps(admission).encode()
        assert path == tmp_path / 'status.json'
        value = state.local_statuses[min(state.local_reads, len(state.local_statuses) - 1)]
        state.local_reads += 1
        state.now += state.local_delay
        return json.dumps(value).encode()
    def processes(paths):
        value = state.live_roles[min(state.role_reads, len(state.live_roles) - 1)]
        state.role_reads += 1
        return deepcopy(value)
    def request(path, **kwargs):
        assert 0 < kwargs['timeout'] <= 5 and kwargs['max_bytes'] == 2 * 1024 * 1024
        state.requests.append((path, kwargs['timeout']))
        if path == '/status.json':
            value = state.http_statuses[min(state.http_reads, len(state.http_statuses) - 1)]
            if state.http_reads:
                state.now += min(state.http_delay, kwargs['timeout'])
            state.http_reads += 1
            return 200, json.dumps(value)
        if path == '/health_check?ready=1':
            return 200, 'OK'
        return 200, json.dumps(terminal)
    namespace = {'time': SimpleNamespace(monotonic=lambda: state.now,
        monotonic_ns=lambda: int(state.now * 1_000_000_000), sleep=sleep),
        'authority': shared_authority, 'resumption': resumption,
        'private_read': private_read, 'process_identities': processes,
        'current_boot': lambda: boot('200'), 'sha': shared_authority.sha,
        'quote': __import__('urllib.parse', fromlist=['quote']).quote}
    exec(compile(ast.Module(body=methods, type_ignores=[]), str(PROOF.with_name('playground_control_restart.py')), 'exec'), namespace)
    reader = SimpleNamespace(deadline=670.0, roles=deepcopy(anchor), boot=boot('200'),
        paths=SimpleNamespace(state_dir=tmp_path, status_file=tmp_path / 'status.json'),
        original=original, preflight={'local_inputs_sha256': {}, 'preboot': boot('100')},
        previous_hosts=None, _epoch=lambda: {'device': 4, 'inode': 5})
    def validate_cut(cut, *args, **kwargs):
        state.validated.append(deepcopy(cut))
        return namespace['_validate_cut'](reader, cut, *args, **kwargs)
    reader._validate_cut = validate_cut
    if '_validate_projection' in namespace:
        reader._validate_projection = MethodType(namespace['_validate_projection'], reader)
    state.reader = reader
    state.cut = lambda **kwargs: namespace['_cut'](reader, current, current['hosts'], audit, {},
        state.initial_status, request, 'key', **kwargs)
    return state


def test_playground_restart_cut_retries_stale_status_roles_until_both_match_anchor(restart_role_convergence):
    worker = restart_role_convergence
    worker.local_statuses = [worker.status(worker.anchor)]
    # Local status refreshes first; HTTP remains stale until the second retry.
    worker.http_statuses = [worker.status(worker.stale), worker.status(worker.stale),
                            worker.status(worker.anchor)]
    cut = worker.cut()
    assert cut['role_processes'] == cut['local_status']['role_processes'] == cut['http_status']['role_processes'] == worker.anchor
    assert worker.local_reads == 2 and worker.http_reads == 3 and worker.role_reads == 3
    assert worker.sleeps == [1, 1] and len(worker.validated) == 1


def test_playground_restart_cut_never_converging_status_roles_refuse_with_named_proof_failure(restart_role_convergence):
    worker = restart_role_convergence
    with pytest.raises(AssertionError, match='restart proof-side status roles did not converge'):
        worker.cut()
    assert worker.local_reads == 3 and worker.http_reads == 4 and worker.role_reads == 4
    assert worker.sleeps == [1, 1, 1] and worker.validated == []


@pytest.mark.parametrize('replacement', ['initial-cut', 'during-refresh'])
def test_playground_restart_cut_status_convergence_cannot_accept_new_role_incarnation(restart_role_convergence, replacement):
    worker = restart_role_convergence
    from copy import deepcopy
    changed = deepcopy(worker.anchor)
    changed[next(iter(changed))] = [['124', '201']]
    worker.live_roles = [changed] if replacement == 'initial-cut' else [worker.anchor, changed]
    worker.local_statuses = [worker.status(changed)]
    if replacement == 'initial-cut':
        worker.initial_status = worker.status(changed)
    worker.http_statuses = [worker.status(changed)] if replacement == 'initial-cut' else [worker.status(worker.stale), worker.status(changed)]
    with pytest.raises(AssertionError, match='restart role incarnation changed'):
        worker.cut()
    assert worker.reader.roles == worker.anchor and worker.validated == []
    assert worker.role_reads == (1 if replacement == 'initial-cut' else 2)


@pytest.mark.parametrize('budget', ['reader-deadline', 'publication-deadline', 'fifteen-second-window', 'local-read-expiry'])
def test_playground_restart_cut_status_role_convergence_respects_deadlines(restart_role_convergence, budget):
    worker = restart_role_convergence
    kwargs = {}
    if budget == 'reader-deadline':
        worker.reader.deadline = worker.now + 0.25
    elif budget == 'publication-deadline':
        kwargs['deadline'] = int((worker.now + 0.25) * 1_000_000_000)
    elif budget == 'fifteen-second-window':
        worker.http_delay = 5.0
    else:
        worker.reader.deadline = worker.now + 1.25
        worker.local_delay = 0.5
    with pytest.raises(AssertionError, match='restart proof-side status roles did not converge'):
        worker.cut(**kwargs)
    assert worker.validated == [] and all(0 < seconds <= 1 for seconds in worker.sleeps)
    assert worker.now - 100.0 <= 15
    if budget in ('reader-deadline', 'publication-deadline', 'local-read-expiry'):
        assert worker.http_reads == 1  # Expiry cannot dispatch another HTTP read.
    else:
        assert worker.local_reads == 3 and worker.http_reads == 4
        assert [timeout for path, timeout in worker.requests if path == '/status.json'] == [5, 5, 5, 2]


@pytest.fixture(params=['normal-ready', 'receipt-bound', 'receipt-revision', 'journal', 'revision',
                        'role-health', 'publication', 'controller-alive', 'admission', 'host-floor'])
def invalid_restart_projection(request, restart_role_convergence):
    worker = restart_role_convergence
    projection = worker.status(worker.stale)
    path, value = {
        'normal-ready': (('normal_ready',), False),
        'receipt-bound': (('local_receipt_bound',), False),
        'receipt-revision': (('local_applied_revision_id',), 'foreign'),
        'journal': (('journal_phase',), 'applying'),
        'revision': (('desired_revision',), 'foreign'),
        'role-health': (('role_health', 0, 'ok'), False),
        'publication': (('publication', 'runtime_generation'), 5),
        'controller-alive': (('controller_alive',), False),
        'admission': (('admission', 'consumers'), False),
        'host-floor': (('publication', 'host_generation'), 1),
    }[request.param]
    target = projection
    for field in path[:-1]:
        target = target[field]
    target[path[-1]] = value
    kwargs = {}
    if request.param == 'host-floor':
        projection['host_generation'] = 1
        kwargs['floor'] = {'host': 2}
    return SimpleNamespace(worker=worker, projection=projection, kwargs=kwargs, mutation=request.param)


@pytest.mark.parametrize('surface', ['local', 'http'])
def test_playground_restart_cut_p1_rejects_invalid_initial_projection_before_healthy_convergence(invalid_restart_projection, surface):
    invalid = invalid_restart_projection
    worker = invalid.worker
    healthy = worker.status(worker.anchor)
    if invalid.mutation in ('normal-ready', 'receipt-bound'):
        # Reviewer counterexample: the unhealthy observation's roles already
        # match the anchor, while the other projection alone triggers retry.
        invalid.projection['role_processes'] = worker.anchor
    worker.local_statuses = [healthy]
    worker.http_statuses = [worker.status(worker.stale), healthy]
    if surface == 'local':
        worker.initial_status = invalid.projection
    else:
        worker.http_statuses[0] = invalid.projection
    with pytest.raises(AssertionError):
        worker.cut(**invalid.kwargs)
    assert worker.local_reads == 0 and worker.http_reads == 1 and worker.role_reads == 1
    assert worker.sleeps == [] and worker.validated == []


@pytest.mark.parametrize('surface', ['local', 'http'])
def test_playground_restart_cut_p1_rejects_invalid_refresh_projection_before_healthy_convergence(invalid_restart_projection, surface):
    invalid = invalid_restart_projection
    worker = invalid.worker
    healthy = worker.status(worker.anchor)
    worker.local_statuses = [worker.status(worker.stale), healthy]
    worker.http_statuses = [worker.status(worker.stale), worker.status(worker.stale), healthy]
    if surface == 'local':
        worker.local_statuses[0] = invalid.projection
    else:
        worker.http_statuses[1] = invalid.projection
    with pytest.raises(AssertionError):
        worker.cut(**invalid.kwargs)
    assert worker.local_reads == 1 and worker.http_reads == (1 if surface == 'local' else 2)
    assert worker.role_reads == 1 and worker.sleeps == [1] and worker.validated == []


@pytest.mark.parametrize('observation', ['missing-transport', 'missing-normal-ready', 'invalid-captured-controller'])
def test_playground_restart_cut_p1_local_projection_only_inherits_captured_http_transport_fields(restart_role_convergence, observation):
    worker = restart_role_convergence
    local = worker.status(worker.anchor)
    for field in ('controller_alive', 'admission'):
        del local[field]
    worker.initial_status = dict(local)
    worker.local_statuses = [local]
    worker.http_statuses = [worker.status(worker.stale), worker.status(worker.anchor)]
    if observation == 'missing-normal-ready':
        del worker.initial_status['normal_ready']
        with pytest.raises(KeyError, match='normal_ready'):
            worker.cut()
    elif observation == 'invalid-captured-controller':
        worker.http_statuses[0]['controller_alive'] = False
        with pytest.raises(AssertionError):
            worker.cut()
    else:
        cut = worker.cut()
        assert cut['local_status'] == local
        assert not {'controller_alive', 'admission'} & set(cut['local_status'])
        assert worker.local_reads == 1 and worker.http_reads == 2
        return
    assert worker.local_reads == 0 and worker.http_reads == 1
    assert worker.sleeps == [] and worker.validated == []


@pytest.mark.parametrize('missing_field', ['controller_alive', 'admission', None],
                         ids=['missing-controller-alive', 'missing-admission', 'own-transport-fields'])
def test_playground_restart_cut_p2_refreshed_http_requires_own_transport_fields_before_retry(restart_role_convergence, missing_field):
    worker = restart_role_convergence
    healthy = worker.status(worker.anchor)
    fresh_http = worker.status(worker.stale) if missing_field else healthy
    if missing_field:
        del fresh_http[missing_field]
    # The preceding HTTP observation supplies both fields; it must not repair
    # a missing field in the next HTTP observation, even while roles lag.
    worker.local_statuses = [worker.status(worker.stale), healthy] if missing_field else [healthy]
    worker.http_statuses = [worker.status(worker.stale), fresh_http, healthy]
    if missing_field:
        with pytest.raises(KeyError, match=missing_field):
            worker.cut()
        assert worker.role_reads == 1 and worker.validated == []
    else:
        cut = worker.cut()
        assert cut['http_status'] == healthy and worker.role_reads == 2
        assert len(worker.validated) == 1
    assert worker.local_reads == 1 and worker.http_reads == 2
    assert worker.sleeps == [1]


def test_playground_receipt_fallback_behavior_remains_source_covered():
    readback = ast.unparse(next(node for node in ast.parse(PROOF.read_text()).body
                               if isinstance(node, ast.FunctionDef) and node.name == 'control_readback'))
    assert 'assert_control_authority(' in readback and 'restart=restart' in readback
    source = (PROOF.parents[1] / 'executor/tests/test_playground_control_readback.py').read_text()
    assert 'test_control_readback_accepts_actual_normal_and_resumed_public_projections' in source
    assert 'test_control_readback_rejects_wrong_resumption_binding' in source


from test_playground_control_authority import authority
from test_playground_control_readback import resumed_control
from test_playground_control_resumption import checkpoint, helper, boot, PREPARATION
from test_playground_periodic_resumption import REAL_RUN_ONCE


@pytest.fixture
def receipt_restart(checkpoint, monkeypatch, tmp_path, request):
    from copy import deepcopy
    from pathlib import Path
    from playground_control_handoff import ControlHandoff
    import playground_control_restart as restart
    worker = checkpoint
    control = worker.control
    hostname = tmp_path / 'hostname'
    hostname.write_text(worker.binding['container_id'][:12])
    monkeypatch.setattr(restart, 'Path', lambda value: hostname if value == '/etc/hostname' else Path(value))
    monkeypatch.setattr(restart, 'WITNESS', worker.witnesses)
    native_chain = restart.resumption.ControlResumptionChain
    monkeypatch.setattr(restart.resumption, 'ControlResumptionChain', lambda binding: native_chain(binding, worker.base))
    monkeypatch.setattr(restart, 'current_boot', lambda: boot('100'))
    # The native status writer fixture omits the external normal-web ready marker.
    (control.paths.run_dir / 'ready').touch(mode=0o600)
    # Only the external installed-runtime/material boundary is doubled here.
    surface = {'manifest_sha256': 'a' * 64, 'bundle_hashes': {}}
    if getattr(request, 'param', None) == 'large-surface':
        surface['bundle_hashes'] = {'bundle/' + str(index) + '/' + 'x' * 180: 'b' * 64 for index in range(20000)}
    monkeypatch.setattr(restart, 'managed_surface', lambda _: surface)
    restart.preflight(worker.binding, {'container_id': worker.binding['container_id'], 'image_id': 'sha256:' + 'd' * 64,
        'host_pid': 111, 'started_at': 'before'}, PREPARATION, control.paths, control.authority.engine, 'proof_', control.authority.service)
    control.resume(control.reconcile())
    monkeypatch.setattr(restart, 'current_boot', lambda: boot('200'))
    processes = {check.name: deepcopy(check.processes) for check in control.checks}
    monkeypatch.setattr(restart, 'process_identities', lambda _: deepcopy(processes))
    material_checks = []
    monkeypatch.setattr(restart.ControlRestartReader, '_material', lambda self: material_checks.append('material'))
    with ControlHandoff(worker.binding, 'control-restart', worker.base) as handoff:
        with restart.ControlRestartReader(handoff, PREPARATION, control.paths) as reader:
            yield SimpleNamespace(worker=worker, control=control, reader=reader, restart=restart,
                                  handoff=handoff, material_checks=material_checks, surface=surface)


def receipt_readback(worker, request=None, outer_checks=None):
    control = worker.control
    return worker.reader.readback(control.authority.engine, 'proof_', control.authority.service,
                                  request or control.http, 'key', outer_checks=outer_checks)


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
def test_event_independent_restart_two_coherent_sql_audit_cuts_and_completion(receipt_restart):
    from copy import deepcopy
    from sqlalchemy import event
    worker = receipt_restart
    statements, surfaces = [], []
    event.listen(worker.control.authority.engine, 'before_cursor_execute',
                 lambda connection, cursor, statement, *args: statements.append(statement))
    first = receipt_readback(worker, outer_checks=lambda: surfaces.append('surface'))
    second = receipt_readback(worker, outer_checks=lambda: surfaces.append('surface'))
    worker.reader.continuity()
    assert first == second and first[1]['reconciliation'] == 'resumed-normal'
    assert worker.material_checks == ['material'] * 3 and surfaces == ['surface'] * 3
    assert statements and all(statement.lstrip().upper().startswith('SELECT') for statement in statements)
    assert len(worker.reader.cuts) == 2
    for name in ('restart-preflight.json', 'restart-cut-1.json', 'restart-cut-2.json', 'restart-continuity.json'):
        assert (worker.worker.directory / name).is_file()
    assert not (worker.worker.directory / 'resumption-event.json').exists()
    assert not (worker.worker.base / 'armed.json').exists()


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('mutation', ['attempt-set', 'audit-prefix', 'audit-extra', 'receipt', 'snapshot',
                                      'runtime-generation', 'host-regression', 'admission', 'ready', 'roles', 'boot'])
def test_event_independent_restart_second_fresh_sql_audit_cut_rejects_changed_authority(receipt_restart, monkeypatch, mutation):
    from copy import deepcopy
    from sqlalchemy import select, update
    worker = receipt_restart
    control = worker.control
    receipt_readback(worker)
    tables = control.authority.tables
    if mutation == 'attempt-set':
        with control.authority.engine.begin() as connection:
            connection.execute(tables['installation_attempt'].insert(), {'id': 'foreign', 'revision_id': 'revision', 'record': {}})
    elif mutation.startswith('audit'):
        raw = control.authority.helper.AUDIT.read_bytes()
        control.authority.helper.AUDIT.write_bytes((b'foreign' + raw) if mutation == 'audit-prefix' else raw + b'0\t--version\n')
    elif mutation in ('snapshot', 'runtime-generation', 'receipt', 'host-regression'):
        with control.authority.engine.begin() as connection:
            if mutation == 'snapshot':
                snapshot = deepcopy(connection.execute(select(tables['environment_state'].c.snapshot)).scalar_one())
                snapshot['boot_previous_runtime'] = {'kind': 'foreign'}
                connection.execute(update(tables['environment_state']).values(snapshot=snapshot))
            elif mutation == 'runtime-generation':
                connection.execute(update(tables['environment_state']).values(runtime_generation=6))
            elif mutation == 'host-regression':
                connection.execute(update(tables['host_environment']).values(generation=1))
            else:
                record = deepcopy(connection.execute(select(tables['installation_attempt'].c.record)).scalar_one())
                record['terminal']['child_safe'] = False
                connection.execute(update(tables['installation_attempt']).values(record=record))
    elif mutation == 'admission':
        from docassemble_executor.admission import Admission
        Admission(control.paths.state_dir).prepare()
    elif mutation == 'ready':
        control.paths.run_dir.joinpath('ready').unlink()
        control.paths.run_dir.joinpath('ready').touch(mode=0o600)
    elif mutation == 'roles':
        monkeypatch.setattr(worker.restart, 'process_identities', lambda _: {})
    else:
        monkeypatch.setattr(worker.restart, 'current_boot', lambda: boot('300'))
    with pytest.raises((AssertionError, FileNotFoundError)):
        receipt_readback(worker)
    assert len(worker.reader.cuts) == 1 and not (worker.worker.directory / 'restart-cut-2.json').exists()


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('mutation', ['audit', 'ready', 'boot', 'roles', 'chain'])
def test_event_independent_restart_final_continuity_rejects_postcut_replacement(receipt_restart, monkeypatch, mutation):
    worker = receipt_restart
    receipt_readback(worker)
    receipt_readback(worker)
    if mutation == 'audit':
        with worker.control.authority.helper.AUDIT.open('ab') as stream:
            stream.write(b'0\t--version\n')
    elif mutation == 'ready':
        (worker.control.paths.run_dir / 'ready').unlink()
    elif mutation == 'boot':
        monkeypatch.setattr(worker.restart, 'current_boot', lambda: boot('300'))
    elif mutation == 'roles':
        monkeypatch.setattr(worker.restart, 'process_identities', lambda _: {})
    else:
        (worker.worker.directory / 'checkpoint-complete.json').write_bytes(b'{}')
    with pytest.raises((AssertionError, FileNotFoundError)):
        worker.reader.continuity()
    assert not (worker.worker.directory / 'restart-continuity.json').exists()


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('schedule', ['between-cuts', 'sql-http-mixing', 'status-replacement', 'exhaustion'])
def test_event_independent_restart_healthy_periodic_progression_only_in_coherent_cuts(receipt_restart, monkeypatch, schedule):
    from copy import deepcopy
    from datetime import UTC, datetime
    from pathlib import Path
    from sqlalchemy import event
    from docassemble_executor import durable_work, installation, roles
    worker = receipt_restart
    control = worker.control
    from dataclasses import replace
    # Fixture-only locations for run_once.ensure_directories; no shared deployment paths.
    paths = replace(control.paths, da_root=control.paths.state_dir / 'root',
                    log_dir=control.paths.state_dir / 'log', cache_dir=control.paths.state_dir / 'cache',
                    repair_request_file=control.paths.run_dir / 'recovery/requests/repair-request.json')
    monkeypatch.setattr(installation.InstallationPoller, 'run_once', REAL_RUN_ONCE)
    monkeypatch.setattr(installation.Installation, '_now', lambda *_: datetime(2026, 10, 24, tzinfo=UTC))
    monkeypatch.setattr(roles, 'process_identities', lambda _: deepcopy(worker.reader.roles))
    monkeypatch.setattr(installation, 'verify_environment', lambda *args: SimpleNamespace(ok=True))
    installer = installation.Installation(control.authority.engine, lambda *_: False, 'proof_')
    import os
    poller = installation.InstallationPoller(installer, paths, Path(os.environ['DA_DURABLE_WORK_STORE']),
                                             Path(os.environ['DA_QUALIFIED_IMAGE_BASELINE']))
    def forbidden(*args, **kwargs):
        pytest.fail('periodic restart proof dispatched replay or consumer')
    monkeypatch.setattr(installation.InstallationPoller, '_report_normal', forbidden)
    monkeypatch.setattr(installation.Installation, 'report_terminal', forbidden)
    monkeypatch.setattr('docassemble_executor.consumers.run_consumer', forbidden)
    def turn():
        assert poller.run_once(retain_live_health=True) == 'healthy'
        durable_work.continue_requests(installer, paths)
        durable_work.publish_live_status(installer, paths)
    receipt_readback(worker)
    if schedule == 'between-cuts':
        turn()
        _, status = receipt_readback(worker)
        assert status['host_generation'] == 3 and len(worker.reader.cuts) == 2
        worker.reader.continuity()
        return
    changed = [False]
    statuses = [0]
    def mixed_http(url, **kwargs):
        if url == '/status.json':
            statuses[0] += 1
            if schedule == 'exhaustion' or not changed[0]:
                turn()
                changed[0] = True
        return control.http(url, **kwargs)
    if schedule == 'status-replacement':
        native_capture = worker.restart.authority.read_control_capture
        def capture(*args, **kwargs):
            result = native_capture(*args, **kwargs)
            if kwargs.get('timeout_ms') and not changed[0]:
                turn()
                changed[0] = True
            return result
        monkeypatch.setattr(worker.restart.authority, 'read_control_capture', capture)
    if schedule == 'exhaustion':
        with pytest.raises(AssertionError, match='exhausted live window'):
            receipt_readback(worker, mixed_http)
        assert len(worker.reader.cuts) == 1 and statuses[0] <= 8
    else:
        _, status = receipt_readback(worker, mixed_http if schedule == 'sql-http-mixing' else None)
        assert status['host_generation'] >= 3 and len(worker.reader.cuts) == 2
        worker.reader.continuity()


@pytest.mark.parametrize('next_value', ['/package_preview', 'http://127.0.0.1/package_preview?test=1&amp;other=2'])
def test_playground_browser_replays_rendered_next_and_reg_next_with_cookie_only_admin_proof(tmp_path, monkeypatch, next_value):
    import http.server
    import http.cookiejar
    import threading
    import urllib.parse
    import urllib.request
    from pathlib import Path
    from test_playground_proof_timing import proof_functions
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    from playground_browser_session import BrowserRedirects, authenticate_browser, sign_in_form
    requests = []
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def reply(self, code, body='', headers=()):
            self.send_response(code)
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body.encode())
        def do_GET(self):
            requests.append(('GET', self.path, self.headers.get('Cookie', ''), self.headers.get('X-API-Key')))
            if self.path.startswith('/user/sign-in'):
                # Render the real server port only for this native HTTP fixture.
                rendered = next_value.replace('http://127.0.0.1/', 'http://127.0.0.1:' + str(self.server.server_port) + '/')
                self.reply(200, '<input name="csrf_token" value="TOKEN"><input name="next" value="' + rendered + '"><input name="reg_next" value="/package_preview">', [('Set-Cookie', 'csrf=present; Path=/')])
            elif self.path.startswith('/package_preview') and 'session=admin' in self.headers.get('Cookie', ''):
                self.reply(200, '<h1>Managed package changes</h1><form id="upgrade"></form>')
            else:
                self.reply(403)
        def do_POST(self):
            form = urllib.parse.parse_qs(self.rfile.read(int(self.headers['Content-Length'])).decode())
            requests.append(('POST', self.path, self.headers.get('Cookie', ''), form))
            assert form['csrf_token'] == ['TOKEN'] and form['reg_next'] == ['/package_preview']
            assert form['password'] == ['FixtureAdmin101!'] and 'csrf=present' in self.headers.get('Cookie', '')
            self.reply(302, headers=[('Set-Cookie', 'session=admin; Path=/'), ('Location', form['next'][0])])
    server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # Extraction runs the actual session transport, with only API-key creation doubled.
    namespace = proof_functions({'session', 'redacted_body', 'breadcrumb'}, TIMING=None,
        ROOT=tmp_path, http=__import__('http'), urllib=__import__('urllib'), json=json, re=re,
        uuid=__import__('uuid'), BrowserRedirects=BrowserRedirects, authenticate_browser=authenticate_browser,
        SESSION_CREDENTIALS={}, run=lambda _: 'PROOF_KEY=' + 'A' * 32 + '\nREAD_KEY=' + 'B' * 32 + '\n')
    try:
        namespace['session'](SimpleNamespace(backend_port=server.server_port, runtime_venv=tmp_path), backend=True)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    evidence = [json.loads(line) for line in (tmp_path / 'http.log').read_text().splitlines()]
    login = next(row for row in evidence if row['initial']['method'] == 'POST')
    assert login['initial'] == {'path': '/user/sign-in', 'method': 'POST', 'status': 302}
    assert login['terminal'] == {'path': '/package_preview', 'method': 'GET', 'status': 200}
    assert evidence[-1]['terminal'] == {'path': '/package_preview', 'method': 'GET', 'status': 200}
    assert all(request[3] is None for request in requests if request[0] == 'GET')
    raw = (tmp_path / 'http.log').read_text()
    assert all(value not in raw for value in ('TOKEN', 'FixtureAdmin101!', 'session=admin', 'csrf=present'))


@pytest.mark.parametrize('browser', [False, True, None], ids=['bridge-only', 'browser', 'default-browser'])
def test_playground_session_browser_flag_scopes_authentication_when_sign_in_is_503(tmp_path, monkeypatch, browser):
    import http.cookiejar
    import io
    import urllib.error
    import urllib.request
    import uuid
    from test_playground_proof_timing import proof_functions
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    from playground_browser_session import BrowserRedirects
    auth_calls, http_calls, key_calls, breadcrumbs = [], [], [], []
    def open_request(request, **kwargs):
        http_calls.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 503, 'Unavailable', {}, io.BytesIO(b'not ready'))
    monkeypatch.setattr(urllib.request, 'build_opener', lambda *args: SimpleNamespace(open=open_request))
    namespace = proof_functions({'session', 'redacted_body'}, ROOT=tmp_path, http=http, urllib=urllib,
        json=json, re=re, uuid=uuid, BrowserRedirects=BrowserRedirects, SESSION_CREDENTIALS={},
        breadcrumb=lambda *args, **kwargs: breadcrumbs.append((args, kwargs)))
    def authenticate_browser(request, base):
        auth_calls.append(base)
        code, _ = request('/user/sign-in')
        assert code == 200, 'browser sign-in unavailable'
    def run(argv):
        key_calls.append(argv)
        return 'PROOF_KEY=' + 'A' * 32 + '\nREAD_KEY=' + 'B' * 32 + '\n'
    monkeypatch.setitem(namespace, 'authenticate_browser', authenticate_browser)
    monkeypatch.setitem(namespace, 'run', run)
    paths = SimpleNamespace(backend_port=8080, runtime_venv=tmp_path)
    kwargs = {} if browser is None else {'browser': browser}
    if browser is False:
        request, key, read = namespace['session'](paths, **kwargs)
        assert auth_calls == http_calls == breadcrumbs == []
        assert len(key_calls) == 1 and (key, read) == ('A' * 32, 'B' * 32)
        assert list(namespace['SESSION_CREDENTIALS'].values()) == [['manage_packages', 'read_packages'], ['read_packages']]
        # The same transport would refuse sign-in; creating an API-only session must not try it.
        assert request('/user/sign-in') == (503, 'not ready')
    else:
        with pytest.raises(AssertionError, match='browser sign-in unavailable'):
            namespace['session'](paths, **kwargs)
        assert auth_calls == ['http://127.0.0.1'] and key_calls == []
        assert breadcrumbs == [(('sign-in-post',), {'success': False})]
    assert http_calls == ['http://127.0.0.1/user/sign-in']


@pytest.mark.parametrize('stage', ['qualified-disabled', 'install'])
def test_playground_main_scopes_browser_and_normal_health_but_preserves_fence_snapshots(tmp_path, monkeypatch, stage):
    import os
    from contextlib import nullcontext
    from test_playground_proof_timing import proof_functions
    descriptor = tmp_path / 'descriptor'
    monkeypatch.delenv('DA_DURABLE_WORK_STORE', raising=False)
    if stage == 'qualified-disabled':
        descriptor.touch()
        monkeypatch.setenv('DA_QUALIFIED_IMAGE_BASELINE', str(descriptor))
    else:
        monkeypatch.delenv('DA_QUALIFIED_IMAGE_BASELINE', raising=False)
    paths = SimpleNamespace(runtime_venv=tmp_path)
    request = object()
    session_calls, health_calls, snapshots, saved, ingress = [], [], [], [], []
    def session(actual_paths, **kwargs):
        assert actual_paths is paths
        session_calls.append(kwargs.get('browser', True))
        return request, 'key', 'read'
    def health(actual_request):
        assert actual_request is request
        health_calls.append('normal-health')
        raise AssertionError('normal health unavailable')
    def snapshot(*args):
        snapshots.append(args)
        return {'managed': 'unchanged'}
    namespace = proof_functions({'main'}, ROOT=tmp_path, os=os, DESCRIPTOR=descriptor,
        ExecutorPaths=SimpleNamespace(from_env=lambda: paths), database=lambda: ('engine', 'prefix'),
        Preparation=lambda *args: 'service', session=session, health=health, snapshot=snapshot,
        timed=lambda _: nullcontext(), save=lambda *args: saved.append(args),
        assert_qualified_disabled_ingress=lambda *args: ingress.append(args))
    if stage == 'qualified-disabled':
        namespace['main'](stage)
        assert session_calls == [False] and health_calls == []
        assert ingress == [(paths, request, 'key')]
        assert len(snapshots) == 2 and snapshots[0][-1] == 'baseline'
        assert saved == [('qualified-disabled-baseline.json', {'managed': 'unchanged'}),
                         ('qualified-disabled-result.json', {'passed': True, 'managed_unchanged': True})]
    else:
        with pytest.raises(AssertionError, match='normal health unavailable'):
            namespace['main'](stage)
        assert session_calls == [True] and health_calls == ['normal-health']
        assert len(snapshots) == 1 and ingress == []


def test_playground_qualified_disabled_backend_session_skips_browser_authentication():
    from test_playground_proof_timing import proof_functions
    calls = []
    def session(paths, **kwargs):
        calls.append(kwargs)
        assert kwargs == {'backend': True, 'browser': False}
        return lambda *args, **kwargs: (409, '{"code":"playground_overlay_disabled"}'), 'key', 'read'
    def request(*args, **kwargs):
        return 403, 'unsupported experimental image-bridge route'
    namespace = proof_functions({'assert_qualified_disabled_ingress'}, json=json,
        assert_no_overlay_state=lambda: None, session=session)
    namespace['assert_qualified_disabled_ingress'](None, request, 'key')
    assert calls == [{'backend': True, 'browser': False}]


@pytest.mark.parametrize('field,value', [('next', 'https://evil.example/'), ('next', '//evil.example/'),
                                       ('reg_next', 'http://evil.example/'), ('next', 'http://user:pass@127.0.0.1/package_preview')])
def test_playground_browser_rejects_cross_origin_or_credentialed_hidden_destinations(monkeypatch, field, value):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    from playground_browser_session import sign_in_form
    fields = {'csrf_token': 'TOKEN', 'next': '/package_preview', 'reg_next': '/package_preview', field: value}
    html = ''.join('<input name="' + name + '" value="' + value + '">' for name, value in fields.items())
    with pytest.raises(AssertionError):
        sign_in_form(html, 'http://127.0.0.1')


@pytest.mark.parametrize('code,terminal_path,html', [(403, '/package_preview', ''),
    (200, '/user/sign-in', '<h1>Managed package changes</h1><form id="upgrade"></form>'),
    (200, '/package_preview', '<h1>Managed package changes</h1>')])
def test_playground_browser_requires_protected_cookie_only_admin_state(monkeypatch, code, terminal_path, html):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    from playground_browser_session import authenticate_browser
    responses = iter([(200, '<input name="csrf_token" value="TOKEN"><input name="next" value="/package_preview">'),
                      (200, ''), (code, html)])
    def request(path, *args, **kwargs):
        assert 'key' not in kwargs
        request.last_response = {'terminal': {'path': terminal_path}}
        return next(responses)
    with pytest.raises(AssertionError):
        authenticate_browser(request, 'http://127.0.0.1')


@pytest.mark.parametrize('failure', [False, True])
def test_playground_normal_proof_credentials_cleanup_is_bounded_scoped_and_fail_closed(tmp_path, monkeypatch, failure):
    from test_playground_proof_timing import proof_functions
    names = {'scratch-proof-scope': ['manage_packages', 'read_packages'], 'scratch-read-scope': ['read_packages']}
    calls = []
    def run(argv, **kwargs):
        assert argv[:3] == ['da-executor', 'run-consumer', '--']
        assert 'scratch-proof-scope' not in ' '.join(argv) and kwargs['timeout'] == 45
        assert json.loads(kwargs['input']) == names
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 1 if failure else 0, '' if failure else 'REVOKED\n', 'SECRET')
    namespace = proof_functions({'cleanup_session_credentials'}, SESSION_CREDENTIALS=dict(names),
        ExecutorPaths=SimpleNamespace(from_env=lambda: SimpleNamespace(runtime_venv=tmp_path)),
        subprocess=SimpleNamespace(run=run), json=json)
    if failure:
        with pytest.raises(AssertionError, match='normal proof credential cleanup unavailable') as error:
            namespace['cleanup_session_credentials']()
        assert 'SECRET' not in str(error.value) and namespace['SESSION_CREDENTIALS'] == names
    else:
        namespace['cleanup_session_credentials']()
        assert namespace['SESSION_CREDENTIALS'] == {}
        namespace['cleanup_session_credentials']()
    assert len(calls) == 1
    code = calls[0][-1]
    # The real cleanup body never receives raw API credentials, and it validates
    # exact scope metadata before deleting only its independently named records.
    assert "info['permissions']==names[info['name']]" in code
    assert "helpers.r.get(redis_key) is None" in code
    assert "json.loads(helpers.r.get(redis_key)).get('name') not in names" in code


@pytest.mark.parametrize('failure', ['exit', 'timeout'])
def test_playground_restart_material_child_refusal_or_timeout_cannot_accept_a_cut(monkeypatch, failure):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_restart as restart
    reader = object.__new__(restart.ControlRestartReader)
    reader.deadline = restart.time.monotonic() + 20
    reader.original = {'original': 'immutable'}
    reader.preflight = {'managed_surface_sha256': 'a' * 64}
    def run(argv, **kwargs):
        assert argv[-1] == 'material' and argv[-2].endswith('playground_control_restart.py')
        assert 0 < kwargs['timeout'] <= 20
        assert json.loads(kwargs['input']) == {'original': reader.original, 'surface_sha256': reader.preflight['managed_surface_sha256']}
        if failure == 'timeout':
            raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
        return subprocess.CompletedProcess(argv, 1, 'SECRET', 'SECRET')
    monkeypatch.setattr(restart.subprocess, 'run', run)
    with pytest.raises((AssertionError, subprocess.TimeoutExpired)) as error:
        reader._material()
    assert 'SECRET' not in str(error.value)


def test_runner_preflight_failure_preserves_bounded_redacted_diagnostic_without_restart(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment'))
    runner = load('playground_preflight_failure_regression', RUNNER)
    binding = {'container_id': 'a' * 64}
    incarnation = {'container_id': binding['container_id'], 'image_id': 'sha256:' + 'b' * 64,
                   'started_at': 'before', 'host_pid': 111}
    commands, preserved = [], []
    secret = 'SECRET_DATABASE_PASSWORD_AND_COOKIE'
    def run(argv, **kwargs):
        commands.append(argv)
        if argv[:3] == ['docker', 'image', 'inspect']:
            return subprocess.CompletedProcess(argv, 0, json.dumps([{'Id': incarnation['image_id']}]), '')
        assert argv[-1] == 'preflight' and kwargs['check'] is False and kwargs['timeout'] == 600
        return subprocess.CompletedProcess(argv, 1, secret * 3000,
            'Traceback (most recent call last):\n  File "/repo/uv-experiment/preparation/playground_control_restart.py", line 60, in preflight\n'
            '    arbitrary secrets: ' + secret + '\nAssertionError: restart preflight original authority changed\n')
    monkeypatch.setattr(runner, 'inspect_control', lambda *args: incarnation)
    monkeypatch.setattr(runner, 'preserve_failed_stage', lambda *args: preserved.append(args[-1]))
    with pytest.raises(RuntimeError, match='control-preflight stage refused'):
        runner.restart_control(run, tmp_path, binding['container_id'], binding, 'image')
    record = json.loads((tmp_path / 'control-preflight-failure.json').read_text())
    assert record['stage'] == 'control-preflight' and record['exit'] == 1
    assert 'playground_control_restart.py:60 in preflight' in record['stderr']
    assert 'AssertionError: restart preflight original authority changed' in record['stderr']
    assert secret not in json.dumps(record) and len(json.dumps(record)) < 4096
    assert not any(argv[:2] == ['docker', 'restart'] for argv in commands)
    assert preserved == ['control-restart']


def test_playground_runtime_alias_keeps_global_nofollow_walker_and_rewrites_only_proof_paths(monkeypatch):
    import errno
    import os
    from pathlib import Path
    from dataclasses import replace
    from docassemble_executor.paths import ExecutorPaths
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_restart as restart
    assert os.readlink('/var/run') == '/run'
    with pytest.raises(OSError) as error:
        restart._open_directory(Path('/var/run'))
    assert error.value.errno in (errno.ENOTDIR, errno.ELOOP)
    paths = replace(ExecutorPaths.from_env(), run_dir=Path('/var/run/docassemble'),
                    status_file=Path('/var/run/docassemble/recovery/status.json'),
                    repair_request_file=Path('/var/run/docassemble/recovery/requests/repair-request.json'))
    normalized, binding = restart.canonical_runtime_paths(paths)
    assert normalized.run_dir == Path('/run/docassemble')
    assert normalized.status_file == Path('/run/docassemble/recovery/status.json')
    assert normalized.repair_request_file == Path('/run/docassemble/recovery/requests/repair-request.json')
    for field in paths.__dataclass_fields__:
        if field not in ('run_dir', 'status_file', 'repair_request_file'):
            assert getattr(normalized, field) == getattr(paths, field)
    assert paths.run_dir == Path('/var/run/docassemble') and binding['destination'] == '/run'
    assert restart.canonical_runtime_paths(paths) == (normalized, binding)
    direct = replace(paths, run_dir=Path('/tmp/run'), status_file=Path('/tmp/status'), repair_request_file=Path('/tmp/request'))
    assert restart.canonical_runtime_paths(direct) == (direct, None)


@pytest.mark.parametrize('mutation', ['none', 'relative-target', 'foreign-target', 'regular', 'owner',
                                      'parent-writable', 'target-writable', 'link-replaced', 'target-replaced'])
def test_playground_runtime_alias_refuses_adversarial_metadata_and_replacement(tmp_path, monkeypatch, mutation):
    import os
    from pathlib import Path
    from dataclasses import replace
    from docassemble_executor.paths import ExecutorPaths
    if os.geteuid() != 0:
        pytest.skip('real root-owned runtime alias metadata requires native root')
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_restart as restart
    var, target = tmp_path / 'var', tmp_path / 'run'
    var.mkdir(mode=0o755)
    target.mkdir(mode=0o755)
    alias = var / 'run'
    if mutation == 'regular':
        alias.mkdir()
    else:
        alias.symlink_to('../run' if mutation == 'relative-target' else '/foreign' if mutation == 'foreign-target' else '/run')
    if mutation == 'owner':
        os.chown(alias, 33, 33, follow_symlinks=False)
    if mutation == 'parent-writable':
        var.chmod(0o777)
    if mutation == 'target-writable':
        target.chmod(0o777)
    native_open = restart._open_directory
    opened = [0]
    def open_directory(path):
        assert path in (Path('/var'), Path('/run'))
        opened[0] += 1
        if opened[0] == 3 and mutation == 'link-replaced':
            alias.unlink()
            alias.symlink_to('/run')
        if opened[0] == 4 and mutation == 'target-replaced':
            target.rename(tmp_path / 'retired-run')
            target.mkdir(mode=0o755)
        return native_open(var if path == Path('/var') else target)
    monkeypatch.setattr(restart, '_open_directory', open_directory)
    paths = replace(ExecutorPaths.from_env(), run_dir=Path('/var/run/docassemble'))
    if mutation == 'none':
        normalized, binding = restart.canonical_runtime_paths(paths)
        assert normalized.run_dir == Path('/run/docassemble') and binding['link']['uid'] == 0
    else:
        with pytest.raises(AssertionError):
            restart.canonical_runtime_paths(paths)


@pytest.mark.parametrize('authority', ['boot-gates'], indirect=True)
@pytest.mark.parametrize('receipt_restart', ['large-surface'], indirect=True)
def test_playground_preflight_large_surface_keeps_private_record_under_unchanged_handoff_bound(receipt_restart):
    worker = receipt_restart
    canonical = worker.restart.canonical
    sha = worker.restart.sha
    surface_raw = canonical(worker.surface)
    preflight_raw = (worker.worker.directory / 'restart-preflight.json').read_bytes()
    maximum = worker.restart.authority.MAX_BYTES
    assert len(surface_raw) > 4_000_000 > maximum
    assert len(preflight_raw) < maximum
    assert 'managed_surface' not in worker.reader.preflight
    assert worker.reader.preflight['managed_surface_sha256'] == sha(surface_raw)
    # None of the individual manifest/file bindings are dropped by digesting the
    # same complete canonical map. Every single-file change changes its authority.
    for mutate in ('manifest', 'bundle-file'):
        from copy import deepcopy
        changed = deepcopy(worker.surface)
        if mutate == 'manifest':
            changed['manifest_sha256'] = 'c' * 64
        else:
            changed['bundle_hashes'][next(iter(changed['bundle_hashes']))] = 'c' * 64
        assert sha(canonical(changed)) != worker.reader.preflight['managed_surface_sha256']


@pytest.mark.parametrize('mutation', ['manifest', 'file-bytes', 'new-file', 'deleted-file'])
def test_playground_full_managed_surface_digest_changes_on_every_manifest_or_bundle_file_change(tmp_path, monkeypatch, mutation):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_restart as restart
    bundles = tmp_path / 'bundles'
    bundles.mkdir()
    wheel = bundles / 'one.whl'
    wheel.write_bytes(b'original wheel')
    manifest = tmp_path / 'manifest'
    manifest.write_bytes(b'original manifest')
    paths = SimpleNamespace(bundles_dir=bundles, manifest_file=manifest)
    original = restart.sha(restart.canonical(restart.managed_surface(paths)))
    if mutation == 'manifest':
        manifest.write_bytes(b'foreign manifest')
    elif mutation == 'file-bytes':
        wheel.write_bytes(b'foreign wheel')
    elif mutation == 'new-file':
        (bundles / 'foreign.whl').write_bytes(b'extra')
    else:
        wheel.unlink()
    assert restart.sha(restart.canonical(restart.managed_surface(paths))) != original
    material_source = PROOF.with_name('playground_control_restart.py').read_text()
    assert "sha(canonical(managed_surface(paths))) == data['surface_sha256']" in material_source
