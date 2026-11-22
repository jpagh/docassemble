"""Execute the real runner, witness gates and same-container checkpoint body."""
import hashlib
import io
import json
import os
import re
import select
import subprocess
import sys
import uuid
import urllib.error
import urllib.request
from contextlib import ExitStack, nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_playground_control_authority as control_authority_tests
from playground_overlay_fixture import ROOT
from test_playground_control_handoff import binding
from test_playground_proof_timing import proof_functions, source_module
import test_playground_control_readback as control_readback_tests
from test_playground_control_resumption import helper, checkpoint, armed, boot
from test_resumption_capture import fixed_code, orchestrate
from resumption_terminal_api_fixture import API_KEY

authority = control_authority_tests.authority
published_control = control_readback_tests.published_control

PROOF = ROOT / 'uv-experiment/preparation/playground_install_proof.py'


@pytest.mark.parametrize('failure', ['none', 'control-nonzero', 'control-timeout', 'control-checkpoint-nonzero',
                                      'control-checkpoint-timeout', 'control-restart-nonzero', 'container-replaced',
                                      'explicit-restart-nonzero', 'explicit-restart-timeout', 'explicit-restart-oserror',
                                      'readiness-failure', 'readiness-timeout', 'readiness-oserror'])
def test_control_runner_same_identity_order_bounds_and_failure_preservation(tmp_path, monkeypatch, failure):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment'))
    runner = source_module(ROOT / 'uv-experiment/run-playground-install-proof.py')
    monkeypatch.setenv('PROOF_EVIDENCE_DIR', str(tmp_path))
    events, proof_commands, fixed_actions = [], [], []
    original = b'independent generated Scratch26 ZIP bytes'
    digest = hashlib.sha256(original).hexdigest()
    container = 'b' * 64
    inspections = 0
    restarted = False
    image_id = 'sha256:' + 'd' * 64
    import tarfile
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode='w'): pass
    def run(argv, **kwargs):
        nonlocal inspections, restarted
        events.append(argv)
        assert 0 < kwargs['timeout'] <= 600
        output = ''
        if argv[:2] == ['docker', 'run']:
            output = container if runner.NAMES[4] in argv else 'a' * 64
        if argv[:2] == ['docker', 'inspect']:
            if '--format' in argv:
                inspections += 1
                output = 'f' * 64 if failure == 'container-replaced' and inspections == 2 else container
            else:
                output = json.dumps([{'Id': container, 'Name': '/' + runner.NAMES[4], 'Image': image_id,
                    'HostConfig': {'RestartPolicy': {'Name': 'no', 'MaximumRetryCount': 0}}, 'RestartCount': 0,
                    'State': {'Running': True, 'Pid': 222 if restarted else 111, 'StartedAt': 'second' if restarted else 'first'}}])
        if argv[:3] == ['docker', 'image', 'inspect']:
            output = json.dumps([{'Id': image_id}])
        if argv[:3] == ['docker', 'restart', container]:
            restarted = True
            if failure == 'explicit-restart-nonzero':
                return subprocess.CompletedProcess(argv, 1, 'restart failed', '')
            if failure == 'explicit-restart-timeout':
                raise subprocess.TimeoutExpired(argv, 600)
            if failure == 'explicit-restart-oserror':
                raise OSError('restart unavailable')
        if argv[:3] == ['docker', 'exec', '-i'] and argv[-1] != 'preflight':
            data = json.loads(kwargs['input'])
            operation = data['action']
            fixed_actions.append((operation, len(events) - 1))
            if operation == 'inspect':
                value = {'boot': boot('200' if restarted else '100'), 'python': runner.PYTHON,
                         'producer_sources': runner.producer_source_manifest(ROOT / 'uv-experiment/preparation')}
            elif operation == 'arm':
                value = {'boot': boot(), 'nonce': 'e' * 64, 'authorization_sha256': 'f' * 64}
            elif operation == 'provision': value = {'provisioned': True}
            elif operation == 'revoke': value = {'revoked': True, 'unlinked': True, 'credential_created': True}
            elif operation == 'event':
                value = {'boot': boot('200'), 'image_id': image_id.removeprefix('sha256:'), 'binding': data['binding'],
                         'nonce': 'e' * 64, 'authorization_sha256': 'f' * 64, 'event_sha256': '0' * 64}
            output = runner.canonical(value).decode()
        if argv[:3] == ['docker', 'exec', container] and 'tar' in argv:
            assert '--exclude=terminal-credential.json' in argv and '--exclude=.terminal-credential-escrow' in argv
            return subprocess.CompletedProcess(argv, 0, archive.getvalue(), b'')
        if argv[:3] == ['docker', 'exec', container] and 'curl' in argv:
            if failure == 'readiness-timeout':
                raise subprocess.TimeoutExpired(argv, kwargs['timeout'])
            if failure == 'readiness-oserror':
                raise OSError('readiness unavailable')
            output = '{}' if argv[-1].endswith('status.json') else '400'
        if argv[:2] == ['docker', 'cp'] and argv[2].startswith(container + ':') and argv[2].endswith('/.'):
            if failure != 'none':
                assert kwargs['check'] is False and kwargs['timeout'] == 15
        if argv[:2] == ['docker', 'cp'] and argv[2].endswith('/Scratch26.zip') and ':' in argv[2]:
            Path(argv[-1]).write_bytes(original)
        if argv[:3] == ['docker', 'exec', container] and 'sha256sum' in argv:
            output = digest + '  /tmp/playground-overlay-proof/Scratch26.zip'
        if argv[:3] == ['docker', 'exec', container] and runner.SCRIPT in argv:
            proof_commands.append(argv)
            assert kwargs['timeout'] == 600
            if failure == argv[-1] + '-timeout':
                raise subprocess.TimeoutExpired(argv, 600, output=b'partial stdout', stderr=b'partial stderr')
            if failure == argv[-1] + '-nonzero':
                return subprocess.CompletedProcess(argv, 1, 'actual failure output', '')
        return subprocess.CompletedProcess(argv, 0, output, '')
    monkeypatch.setattr(runner.subprocess, 'run', run)
    real_wait = runner.wait_for_boot
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(runner.time, 'monotonic', lambda: clock.now)
    monkeypatch.setattr(runner.time, 'sleep', lambda delay: setattr(clock, 'now', clock.now + delay))
    def readiness(*args, **kwargs):
        events.append(('ready', args[2], args[3]))
        if args[3] == 'control-restart' and failure.startswith('readiness-'):
            return real_wait(*args, **{**kwargs, 'timeout': 0.05})
    monkeypatch.setattr(runner, 'wait_for_boot', readiness)
    monkeypatch.setattr(runner, 'refuse_existing', lambda *args, **kwargs: events.append(('protected', kwargs)))
    monkeypatch.setattr(runner, 'cleanup', lambda *args, **kwargs: events.append(('cleanup', kwargs)))
    if failure == 'none':
        runner.main()
    else:
        with pytest.raises((RuntimeError, subprocess.TimeoutExpired, AssertionError, OSError)):
            runner.main()
    stages = [argv[-1] for argv in proof_commands]
    expected = ['control', 'control-checkpoint', 'control-restart']
    cutoff = (1 if failure.startswith('control-') and not failure.startswith(('control-checkpoint-', 'control-restart-'))
              else 2 if failure.startswith(('control-checkpoint-', 'explicit-restart-', 'readiness-'))
              else 1 if failure == 'container-replaced' else 3)
    assert stages == expected if failure == 'none' else stages == expected[:cutoff]
    identities = []
    for argv in proof_commands:
        options = argv[argv.index(runner.SCRIPT) + 1:-1]
        parsed = dict(zip(options[::2], options[1::2], strict=True))
        assert parsed['--control-zip-sha256'] == digest and parsed['--control-container-id'] == container
        assert re.fullmatch('[0-9a-f]{32}', parsed['--control-run-id'])
        assert parsed['--control-source-sha256'] == runner.source_sha256(ROOT / 'uv-experiment/preparation')
        identities.append(parsed)
    assert all(identity == identities[0] for identity in identities)
    assert len([event for event in events if isinstance(event, list) and event[:2] == ['docker', 'run']]) == 6
    assert events[0] == ('protected', {'containers': runner.NAMES}) and events[-1] == ('cleanup', {'containers': runner.NAMES})
    first = events.index(proof_commands[0])
    configuration = ['docker', 'exec', container, runner.PYTHON, '-c', runner.CONTROL_BACKUP_CONFIGURATION]
    assert events.count(configuration) == 1
    setup = ['docker', 'exec', container, runner.PYTHON, '/repo/uv-experiment/preparation/image_bridge_proof.py', 'setup']
    assert events.index(configuration) < events.index(setup) < first
    assert not any(isinstance(event, list) and runner.CONTROL_BACKUP_CONFIGURATION in event
                   for event in events if event != configuration)
    if len(proof_commands) >= 2:
        second = events.index(proof_commands[1])
        assert not any(isinstance(event, list) and (event[:2] in (['docker', 'run'], ['docker', 'restart']) or event[-1] == 'setup') for event in events[first + 1:second])
    restart = ['docker', 'restart', container]
    assert (restart in events) is (failure in ('none', 'control-restart-nonzero') or failure.startswith(('explicit-restart-', 'readiness-')))
    if restart in events:
        assert events.index(proof_commands[1]) < events.index(restart)
        if len(proof_commands) == 3:
            assert events.index(restart) < events.index(proof_commands[2])
    if failure != 'none':
        failed_stage = ('control-checkpoint' if failure == 'container-replaced' else 'control-restart'
                        if failure.startswith(('explicit-restart-', 'readiness-')) else failure.rsplit('-', 1)[0])
        status = json.loads((tmp_path / (failed_stage + '-failed-copy.json')).read_text())
        assert set(status) == {'root-witness', 'control-private', 'proof'}
        copy_order = []
        for source in ('/tmp/playground-root-witness/.', '/tmp/playground-control-proof/.', '/tmp/playground-overlay-proof/.'):
            copied = next(i for i, event in enumerate(events) if isinstance(event, list) and (
                event[:2] == ['docker', 'cp'] and event[2] == container + ':' + source or
                source == '/tmp/playground-control-proof/.' and event[:3] == ['docker', 'exec', container] and 'tar' in event))
            assert first < copied < len(events) - 1
            copy_order.append(copied)
        assert copy_order == sorted(copy_order)
        assert all(row == {'outcome': 'returned', 'exit': 0} for row in status.values())
        for label in ('root-witness', 'control-private'):
            assert (tmp_path / (failed_stage + '-failed-' + label)).stat().st_mode & 0o777 == 0o700
        if failure.startswith(('explicit-restart-', 'readiness-')):
            assert len(proof_commands) == 2 and events.index(restart) < copy_order[0]
            assert clock.now <= 0.05
    assert fixed_actions == [], 'active restart must not use event credential protocol'


def overlay_catalog():
    return {'docassemble-qualified26': {'owner': '1', 'project': 'default', 'name': 'docassemble-qualified26',
                                       'import_name': 'docassemble.Qualified26', 'slot': 'a' * 32}}


def observation(site):
    # Real producer semantics: workspace UUID differs from final catalog slot.
    workspace = site / '.staging' / ('f' * 32)
    return {'pid': 42, 'uid': 33, 'executable': '/usr/local/libexec/uv-pinned', 'witness_uid': 0, 'exit': 0,
            'argv': ['/usr/local/libexec/uv-pinned', '--no-config', 'pip', 'install', '--no-deps', '--offline',
                     '--no-build', '--no-build-isolation', '--target', str(workspace / 'site'),
                     str(workspace / 'wheels/docassemble_qualified26-1-py3-none-any.whl')]}


@pytest.mark.parametrize('failure', ['none', 'body', 'no-ready', 'nonzero', 'wait-timeout', 'missing', 'malformed', 'uid', 'flags', 'target', 'wheel', 'audit-append'])
def test_control_execute_commits_only_after_real_private_witness_validation(authority, tmp_path, monkeypatch, failure):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_handoff as helper
    bind = binding()
    bind['source_sha256'] = helper.source_sha256(PROOF.parent)
    bind['zip_sha256'] = authority.expected['original_zip_sha256']
    site, witness_root = tmp_path / 'site', tmp_path / 'witness'
    row = observation(site)
    if failure == 'uid':
        row['uid'] = 0
    elif failure == 'flags':
        row['argv'].remove('--no-deps')
    elif failure == 'target':
        row['argv'][row['argv'].index('--target') + 1] = '/managed/site'
    elif failure == 'wheel':
        row['argv'][-1] = str(site / 'foreign.whl')
    events = []
    def popen(*args, **kwargs):
        events.append('start')
        if failure != 'missing':
            path = witness_root / 'control.jsonl'
            path.write_text('{broken' if failure == 'malformed' else json.dumps(row) + '\n')
            path.chmod(0o600)
        def wait(*, timeout):
            assert timeout == 10
            events.append('wait')
            if failure == 'audit-append':
                with authority.helper.AUDIT.open('ab') as audit:
                    audit.write(b'0\t--version\n')
            if failure == 'wait-timeout':
                raise subprocess.TimeoutExpired('witness', 10)
            return 1 if failure == 'nonzero' else 0
        # Clean collector exit before body completion remains a real exit0, not a
        # fake claim of tracing the replacement cohort.
        return SimpleNamespace(stdout=io.StringIO('BAD\n' if failure == 'no-ready' else 'READY\n'),
                               poll=lambda: 0, terminate=lambda: events.append('terminate'), wait=wait)
    monkeypatch.setattr(select, 'select', lambda *args: ([True], [], []))
    hostname = tmp_path / 'hostname'
    hostname.write_text(bind['container_id'][:12])
    def path(value):
        return hostname if value == '/etc/hostname' else Path(value)
    proof = {'authority': authority.expected, 'overlay_catalog': overlay_catalog()}
    def body(stage, handoff):
        assert stage == 'control'
        events.append('body')
        assert not (tmp_path / 'private' / bind['run_id'] / 'installed.json').exists()
        if failure == 'body':
            raise RuntimeError('body failed')
        return proof, None, None
    namespace = proof_functions({'execute', 'timed', 'breadcrumb', 'control_witness'}, STAGES=helper.STAGES, TIMING=None,
        WITNESS_FILE=None, ROOT=tmp_path, WITNESS=witness_root, SITE=site, QUALIFIED_OVERLAY='docassemble-qualified26',
        __file__=str(PROOF), cleanup_session_credentials=lambda: None, Path=path, re=re, json=json, sys=sys, sha=helper.sha, private_read=helper.private_read,
        source_sha256=helper.source_sha256, nullcontext=nullcontext, ExitStack=ExitStack, ControlTiming=lambda _: nullcontext(),
        assert_control_audit=authority.helper.assert_control_audit,
        ControlHandoff=lambda binding, stage: helper.ControlHandoff(binding, stage, tmp_path / 'private'),
        subprocess=SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE), main=body, save=lambda *args: events.append('retain'))
    if failure == 'none':
        namespace['execute']('control', bind)
    else:
        with pytest.raises((AssertionError, ValueError, RuntimeError, subprocess.TimeoutExpired, FileNotFoundError)):
            namespace['execute']('control', bind)
    installed = tmp_path / 'private' / bind['run_id'] / 'installed.json'
    assert installed.exists() is (failure == 'none')
    assert events.index('terminate') < events.index('wait')
    if installed.exists():
        record = json.loads(installed.read_bytes())
        assert record['witness'] == {'exit': 0, 'sha256': helper.sha((witness_root / 'control.jsonl').read_bytes())}
        assert events.index('body') < events.index('wait') < events.index('retain')


@pytest.mark.parametrize('mutation', ['none', 'bundle-bytes', 'authority-at-lock', 'authority-after-drain',
                                     'receipt-after-drain', 'http-before-drain', 'http-after-restore', 'zip', 'catalog'])
def test_control_checkpoint_dispatch_fresh_snapshots_order_and_no_second_install(authority, tmp_path, monkeypatch, mutation):
    from test_playground_control_authority import mutate
    monkeypatch.setenv('DA_QUALIFIED_IMAGE_BASELINE', str(tmp_path / 'descriptor'))
    monkeypatch.setenv('DA_DURABLE_WORK_STORE', str(tmp_path / 'store'))
    for name in ('DA_MANAGED_ARTIFACT_ROOT', 'DA_EXECUTOR_ARTIFACT_ROOT'):
        monkeypatch.setenv(name, str(tmp_path / name))
    descriptor = tmp_path / 'descriptor'
    descriptor.write_text('{}')
    site = tmp_path / 'site'
    site.mkdir()
    catalog = overlay_catalog()
    (site / 'active.json').write_text(json.dumps(catalog))
    archive = tmp_path / 'Scratch26.zip'
    if mutation == 'zip':
        archive.write_bytes(b'foreign ZIP')
    elif mutation == 'catalog':
        changed = overlay_catalog()
        changed['docassemble-qualified26']['slot'] = 'f' * 32
        (site / 'active.json').write_text(json.dumps(changed))
    paths = authority.paths
    paths.bundles_dir = tmp_path / 'bundles'
    paths.bundles_dir.mkdir()
    wheel = paths.bundles_dir / 'one.whl'
    wheel.write_bytes(b'fresh managed bundle')
    paths.runtime_venv = tmp_path / 'runtime'
    paths.manifest_file = tmp_path / 'manifest'
    paths.manifest_file.write_text('original')
    paths.state_dir, paths.da_root = tmp_path / 'state', tmp_path / 'app'
    paths.status_file = tmp_path / 'status.json'
    from docassemble_executor.journal import Journal
    from docassemble_executor.state import AppliedState
    from docassemble_executor import controller
    control_readback_tests.normal_control_context(paths, Journal.load(paths.journal_file), AppliedState.load(paths.applied_file))
    from docassemble_executor.admission import Admission, start_ingress
    from docassemble_executor.authority import MutationLock, mutation_fd
    from docassemble_executor.capabilities import Capabilities
    from sqlalchemy import event
    import playground_runtime_quiescence as quiescence
    admission = Admission(paths.state_dir)
    admission.open(consumers=True)
    ingress = start_ingress(0, 0, admission, lambda: controller.status(paths))
    events, http_modes, graph_modes, statements = [], [], [], []
    event.listen(authority.engine, 'before_cursor_execute',
                 lambda conn, cursor, statement, *args: statements.append(statement))
    proof = {'authority': authority.expected, 'overlay_catalog': catalog}
    bind = dict(binding(), zip_sha256=authority.expected['original_zip_sha256'])
    handoff = SimpleNamespace(binding=bind, previous={'proof': proof})
    def request(url, **kwargs):
        if url in ('/health_check?ready=1', '/status.json'):
            with urllib.request.urlopen('http://127.0.0.1:' + str(ingress.server_port) + url, timeout=5) as response:
                return response.code, response.read().decode()
        http_modes.append(admission.state()['mode'])
        if mutation == 'http-before-drain' or (mutation == 'http-after-restore' and 'restore' in events):
            return 503, 'backend unavailable'
        with Capabilities(paths.state_dir, role='web').accept(recovery_http=True) as caller:
            return authority.request(url, **kwargs) if caller is not None else (503, 'admission closed')
    def locked(state_dir, *, wait_seconds):
        assert wait_seconds == 60
        events.append('lock')
        if mutation == 'authority-at-lock':
            mutate(authority, 'environment_state', ['desired_revision_id'], 'foreign')
        return MutationLock(state_dir, wait_seconds=wait_seconds)
    def drained_web(*args, **kwargs):
        assert admission.state()['mode'] == 'draining'
        events.append('drain-web')
        if mutation == 'authority-after-drain':
            mutate(authority, 'environment_state', ['desired_revision_id'], 'foreign')
        if mutation == 'receipt-after-drain':
            changed = deepcopy(authority.journal)
            changed['operation']['binding']['host_id'] = 'foreign'
            paths.journal_file.write_text(json.dumps(changed))
        return True
    monkeypatch.setattr(quiescence, 'diagnostics', lambda *args: {})
    monkeypatch.setattr(quiescence, 'stop_programs', lambda *args: None)
    monkeypatch.setattr(quiescence, 'drain_web', drained_web)
    real_graph = authority.helper.read_control_graph
    def read_graph(*args):
        mode = admission.state()['mode']
        graph_modes.append(mode)
        if mode == 'mutating':
            # Both actual flocks are held; admission and the actual HTTP ingress
            # refuse new work. This graph read still executes fresh SELECTs.
            import fcntl
            mutation_fd()
            for name in ('mutation.lock', 'runtime.lock'):
                with (paths.state_dir / name).open('r') as handle:
                    with pytest.raises(BlockingIOError):
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(urllib.error.HTTPError) as error:
                urllib.request.urlopen('http://127.0.0.1:' + str(ingress.server_port) +
                                       '/api/package_update_status?request_id=request', timeout=5)
            assert error.value.code == 503
            error.value.close()
            with admission.request() as accepted:
                assert accepted is False
            events.append('locked-graph')
        start = len(statements)
        graph = real_graph(*args)
        assert len(statements) > start and all(statement.lstrip().upper().startswith('SELECT') for statement in statements[start:])
        return graph
    monkeypatch.setattr(authority.helper, 'read_control_graph', read_graph)
    def capture(service, supplied_paths, claim, **kwargs):
        assert supplied_paths is paths and claim.pre_change['runtime']['revision_id'] == 'revision'
        assert claim.attempt_id != 'attempt'
        assert admission.state()['mode'] == 'mutating' and events[-1] == 'locked-graph'
        events.append('capture')
        checkpoint = paths.da_root / 'backup/checkpoints' / ('capture-' + claim.attempt_id) / 'real-checkpoint.json'
        checkpoint.parent.mkdir(parents=True)
        checkpoint.write_text('{}')
    def restore(*args):
        events.append('restore')
        admission.open(consumers=True)  # External successful restoration seam, after exclusive exit.
        if mutation == 'bundle-bytes':
            wheel.write_bytes(b'changed checkpoint-after bytes')
    def path(value):
        return authority.helper.AUDIT if value == '/var/log/docassemble-uv-invocations.log' else Path(value)
    def forbidden(*args, **kwargs):
        pytest.fail('successor dispatched a second baseline/preparation/install/continuation')
    namespace = proof_functions({'main', 'control_readback', 'health', 'qualified_checkpoint', 'snapshot', 'timed', 'breadcrumb'},
        ROOT=tmp_path, SITE=site, DESCRIPTOR=descriptor, STORE=tmp_path / 'store', TIMING=None, nullcontext=nullcontext,
        AUDIT=authority.helper.AUDIT, read_audit=authority.helper.read_audit,
        ExitStack=ExitStack, os=os, Path=path, json=json, sha=hashlib.sha256, hashlib=hashlib, uuid=uuid,
        SimpleNamespace=SimpleNamespace, select=__import__('sqlalchemy').select, text=__import__('sqlalchemy').text,
        IDENTITIES=('request_id', 'candidate_id', 'result_digest', 'attempt_id', 'revision_id'),
        ExecutorPaths=SimpleNamespace(from_env=lambda: paths), database=lambda: (authority.engine, 'proof_'),
        Preparation=lambda *args: authority.service, session=lambda _: (request, 'key', 'read'),
        assert_control_authority=authority.helper.assert_control_authority,
        assert_control_graph=authority.helper.assert_control_graph,
        inspect_environment=lambda _: {'docassemble-scratch26': '1'}, inspect_material=lambda _: {'one': 'original'},
        save=lambda *args: forbidden(), install_qualified_overlay=forbidden, generator=forbidden, run=forbidden,
        MutationLock=locked, exclusive_runtime=quiescence.exclusive_runtime, capture=capture,
        verify_checkpoint=lambda *args: events.append('checkpoint-verify') or {'files': {}},
        verify_backup=lambda *args: events.append('managed-verify') or {'files': {}},
        assert_checkpoint_overlay_exclusion=lambda *args: events.append('both-manifests'), restore_runtime=restore,
        assert_qualified_overlay_isolated=lambda *args: events.append('isolation'),
        assert_qualified_overlay_surface=lambda *args: events.append('surface'))
    # Use real hash decision code; only route the fixed audit path to fixture IO.
    namespace['sha'] = lambda raw: hashlib.sha256(raw).hexdigest()
    namespace['save'] = lambda name, data: events.append('save-' + name) if name.startswith('checkpoint-') else forbidden()
    try:
        if mutation == 'none':
            result = namespace['main']('control-checkpoint', handoff)
            assert result[0] == proof and result[1] == 'control-result.json'
            assert events[:3] == ['isolation', 'surface', 'lock']
            assert events[-2:] == ['isolation', 'surface']
            assert events.index('locked-graph') < events.index('capture') < events.index('checkpoint-verify') < events.index('managed-verify') < events.index('restore')
            assert graph_modes == ['open', 'mutating', 'open'] and http_modes == ['open', 'open']
        else:
            with pytest.raises(AssertionError):
                namespace['main']('control-checkpoint', handoff)
            if mutation in ('zip', 'catalog', 'authority-at-lock', 'authority-after-drain', 'receipt-after-drain', 'http-before-drain'):
                assert 'capture' not in events
                if mutation.endswith('after-drain'):
                    assert graph_modes == ['open', 'mutating'] and http_modes == ['open']
                    assert admission.state()['mode'] == 'mutating' and events[-1] == 'locked-graph'
                if mutation == 'http-before-drain':
                    assert graph_modes == [] and http_modes == ['open'] and events == []
            elif mutation == 'http-after-restore':
                assert graph_modes == ['open', 'mutating'] and http_modes == ['open', 'open']
                assert events[-2:] == ['isolation', 'surface'] and 'restore' in events
            else:
                assert events[-1] == 'restore' and events.count('isolation') == 1
    finally:
        ingress.shutdown()
        ingress.server_close()


@pytest.mark.parametrize('missing_material', [False, True])
def test_control_restart_saves_fresh_full_baseline_before_restart_checks(tmp_path, monkeypatch, missing_material, published_control):
    import base64
    from docassemble_executor.inventory import inspect_environment, inspect_material

    descriptor, store = tmp_path / 'descriptor', tmp_path / 'store'
    descriptor.write_text('{}')
    monkeypatch.setenv('DA_QUALIFIED_IMAGE_BASELINE', str(descriptor))
    monkeypatch.setenv('DA_DURABLE_WORK_STORE', str(store))
    runtime = tmp_path / 'runtime'
    site_packages = runtime / 'lib/python3.14/site-packages'
    dist = site_packages / 'docassemble_scratch26-1.dist-info'
    dist.mkdir(parents=True)
    payload = site_packages / 'scratch-resource.txt'
    original_payload = b'fresh restart installed material'
    payload.write_bytes(original_payload)
    payload_digest = hashlib.sha256(original_payload).hexdigest()
    encoded = base64.urlsafe_b64encode(bytes.fromhex(payload_digest)).decode().rstrip('=')
    (dist / 'METADATA').write_text('Name: docassemble-scratch26\nVersion: 1\n')
    (dist / 'RECORD').write_text(f'scratch-resource.txt,sha256={encoded},{len(original_payload)}\n')
    bundles = tmp_path / 'bundles'
    (bundles / 'nested').mkdir(parents=True)
    wheel = bundles / 'nested/one.whl'
    original_wheel = b'fresh restart retained bundle'
    wheel.write_bytes(original_wheel)
    manifest, audit = tmp_path / 'manifest', tmp_path / 'audit'
    manifest.write_text('fresh restart manifest')
    audit.write_text('fresh restart managed audit')
    paths = SimpleNamespace(bundles_dir=bundles, runtime_venv=runtime, manifest_file=manifest)
    events = []
    rows = {'environment_state': [{'desired_revision_id': 'revision'}],
            'SELECT * FROM proof_package': [{'id': 1, 'name': 'Scratch26'}],
            'SELECT * FROM proof_package_auth': [{'id': 1, 'owner': '1'}]}
    connection = SimpleNamespace(execute=lambda query: SimpleNamespace(mappings=lambda: rows[query]))
    engine = SimpleNamespace(connect=lambda: nullcontext(connection))
    service = SimpleNamespace(tables={'environment_state': 'environment_state'})
    expected_baseline = {'rows': {'environment_state': rows['environment_state'],
                                 'Package': rows['SELECT * FROM proof_package'],
                                 'PackageAuth': rows['SELECT * FROM proof_package_auth']},
                         'inventory': {'docassemble-scratch26': '1'},
                         'material': {'lib/python3.14/site-packages/scratch-resource.txt': payload_digest},
                         'bundle_hashes': {str(wheel): hashlib.sha256(original_wheel).hexdigest()},
                         'manifest': manifest.read_text(), 'managed_audit': audit.read_text()}
    baseline_file = tmp_path / 'control-restart-baseline.json'
    published_control.resume()
    status = json.loads(published_control.request('/status.json')[1])
    monkeypatch.setenv('DA_QUALIFIED_IMAGE_BASELINE', str(descriptor))
    monkeypatch.setenv('DA_DURABLE_WORK_STORE', str(store))
    applied = dict(request_id='request', candidate_id='candidate', result_digest='digest', attempt_id='attempt', revision_id='revision')
    proof = {'authority': {'published_bundle': {'digest': 'd' * 64}}, 'overlay_catalog': overlay_catalog()}
    handoff = SimpleNamespace(previous={'proof': proof})
    def session(supplied_paths):
        assert supplied_paths is paths
        events.append('session')
        return request, 'key', 'read'
    def request(url):
        events.append(url)
        return (200, json.dumps(status)) if url == '/status.json' else (200, '')
    def readback(*args, outer_checks=None):
        assert args[-2:] == (request, 'key') and outer_checks is not None
        assert json.loads(baseline_file.read_text()) == expected_baseline
        events.append('restart-readback')
        outer_checks()
        # A post-scan change cannot retroactively replace the entry observation.
        wheel.write_bytes(b'changed after entry observation')
        payload.write_bytes(b'changed after entry observation')
        manifest.write_text('changed after entry observation')
        audit.write_text('changed after entry observation')
        return applied, status
    def span(label):
        events.append(label)
        return nullcontext()
    def path(value):
        return audit if value == '/var/log/docassemble-uv-invocations.log' else Path(value)
    def forbidden(*args, **kwargs):
        pytest.fail('restart reached installation or checkpoint work')
    namespace = proof_functions({'main', 'snapshot', 'save', 'health', 'timed'},
        ROOT=tmp_path, DESCRIPTOR=descriptor, STORE=store, os=os, Path=path, json=json, hashlib=hashlib,
        AUDIT=audit, read_audit=lambda supplied: supplied.read_bytes(),  # Pure snapshot/material seam.
        TIMING=SimpleNamespace(span=span), nullcontext=nullcontext,
        select=lambda table: table, text=lambda query: query,
        IDENTITIES=('request_id', 'candidate_id', 'result_digest', 'attempt_id', 'revision_id'),
        ExecutorPaths=SimpleNamespace(from_env=lambda: paths), database=lambda: (engine, 'proof_'),
        Preparation=lambda *args: service, session=session, control_readback=readback,
        inspect_environment=inspect_environment, inspect_material=inspect_material,
        json_response_payload=source_module(PROOF.with_name('response_payload.py')).json_response_payload,
        assert_qualified_overlay_isolated=lambda *args: events.append('isolation'),
        assert_qualified_overlay_surface=lambda *args: events.append('surface'),
        qualified_checkpoint=forbidden, install_qualified_overlay=forbidden, generator=forbidden, run=forbidden)
    if missing_material:
        payload.unlink()
        with pytest.raises(FileNotFoundError):
            namespace['main']('control-restart', handoff, restart_reader=SimpleNamespace(readback=readback, bounded_request=request))
        assert not baseline_file.exists() and 'restart-readback' not in events
    else:
        result = namespace['main']('control-restart', handoff, restart_reader=SimpleNamespace(readback=readback, bounded_request=request))
        assert result == (proof, 'control-resumption-result.json',
                          {'passed': True, 'applied': applied, 'no_reapply': True, 'no_promotion': True,
                           'overlay_catalog': proof['overlay_catalog'], 'reconciliation': 'resumed-normal',
                           'first_resumption_capture': 'deferred-not-asserted'})
        assert json.loads(baseline_file.read_text()) == expected_baseline
        assert events[:8] == ['session', 'snapshot-baseline-all', 'snapshot-baseline-rows',
                              'snapshot-baseline-bundles', 'snapshot-baseline-inventory',
                              'snapshot-baseline-material', 'snapshot-baseline-manifest', 'snapshot-baseline-audit']
        assert events[8:12] == ['baseline-save', '/health_check?ready=1', '/status.json', 'handoff-readback']
        assert events[12:] == ['restart-readback', 'isolation', 'surface', 'handoff-readback', 'restart-readback', 'isolation', 'surface']


def test_control_successor_revalidates_retained_witness_bytes_before_body(authority, tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_handoff as helper
    bind = dict(binding(), source_sha256=helper.source_sha256(PROOF.parent),
                zip_sha256=authority.expected['original_zip_sha256'])
    witness = tmp_path / 'witness'
    witness.mkdir(mode=0o700)
    site = tmp_path / 'site'
    row = observation(site)
    retained = witness / 'control.jsonl'
    retained.write_text(json.dumps(row) + '\n')
    retained.chmod(0o600)
    proof = {'authority': authority.expected, 'overlay_catalog': overlay_catalog()}
    with helper.ControlHandoff(bind, 'control', tmp_path / 'private') as handoff:
        handoff.complete(proof, {'exit': 0, 'sha256': helper.sha(retained.read_bytes())})
    row['pid'] += 1  # Still a well-formed observation: only retained byte binding detects it.
    retained.write_text(json.dumps(row) + '\n')
    hostname = tmp_path / 'hostname'
    hostname.write_text(bind['container_id'][:12])
    def path(value):
        return hostname if value == '/etc/hostname' else Path(value)
    def forbidden(*args, **kwargs):
        pytest.fail('changed predecessor witness reached successor body/collector')
    namespace = proof_functions({'execute', 'timed', 'breadcrumb', 'control_witness'}, STAGES=helper.STAGES, TIMING=None,
        WITNESS_FILE=None, ROOT=tmp_path, WITNESS=witness, SITE=site, __file__=str(PROOF), cleanup_session_credentials=lambda: None, Path=path,
        re=re, json=json, sys=sys, sha=helper.sha, private_read=helper.private_read,
        source_sha256=helper.source_sha256, nullcontext=nullcontext, ExitStack=ExitStack, ControlTiming=lambda _: nullcontext(),
        ControlHandoff=lambda binding, stage: helper.ControlHandoff(binding, stage, tmp_path / 'private'),
        subprocess=SimpleNamespace(Popen=forbidden, PIPE=subprocess.PIPE), main=forbidden)
    with pytest.raises(AssertionError, match='predecessor witness changed'):
        namespace['execute']('control-checkpoint', bind)
    assert not (tmp_path / 'private' / bind['run_id'] / 'checkpoint-complete.json').exists()


resumed_control = control_readback_tests.resumed_control


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('failure', ['none', 'first-readback', 'between-readbacks', 'terminate-append', 'wait-append', 'witness-exit', 'witness-evidence',
                                      'final-event', 'final-boot', 'final-epoch', 'final-roles', 'final-journal', 'final-ownership',
                                      'final-receipt', 'final-environment', 'final-host', 'final-local', 'final-http', 'final-zip', 'final-catalog'])
def test_control_restart_real_readbacks_and_final_raw_audit_after_witness_shutdown(fixed_code, tmp_path, monkeypatch, failure):
    from docassemble.base.managed_json import json_response_payload
    from sqlalchemy import select as sql_select, text
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_handoff as helper
    worker = fixed_code
    control = worker.control
    sessions = orchestrate(worker, monkeypatch)
    assert len(sessions) == 1 and sessions[0].sealed
    import playground_control_live as live
    observed_boot = boot('200')
    monkeypatch.setattr(live, 'observe_parent_boot', lambda expected: dict(observed_boot))
    monkeypatch.setattr(live, 'process_identities', lambda paths: {check.name: deepcopy(check.processes) for check in control.checks})
    def authenticated_http(url, **kwargs):
        if url.startswith('/api/package_update_status'):
            response = worker.terminal_app.test_client().get(url, headers={'X-API-Key': kwargs.get('key', '')})
            return response.status_code, response.get_data(as_text=True)
        response = control.http(url, **kwargs)
        if url == '/status.json' and final_http[0]:
            status = json.loads(response[1]); status['publication']['attempt_id'] = 'foreign'
            return response[0], json.dumps(status)
        return response
    final_http = [False]
    proof = control.proof
    immutable = helper.canonical(proof)
    bind = worker.binding
    paths = control.paths
    paths = SimpleNamespace(**dict(paths.__dict__, manifest_file=tmp_path / 'manifest'))
    paths.manifest_file.write_text('retained image material')
    # ExecutorPaths already supplies bundles_dir; use this real retained tree for
    # snapshot, with only installed runtime observations doubled below.
    paths.bundles_dir = Path(os.environ['DA_DURABLE_WORK_STORE'])
    private, witness = worker.base, worker.witnesses
    predecessor = (private / bind['run_id'] / 'checkpoint-complete.json').read_bytes()
    events = []
    audit = control.authority.helper.AUDIT
    def append():
        with audit.open('ab') as handle:
            handle.write(b'0\t--version\n')
    original_audit = control.authority.helper.assert_control_audit
    def check_audit(expected=None, *, restart=False):
        assert expected == proof['authority']['managed_audit_sha256'] and restart is True
        events.append('audit')
        return original_audit(expected, restart=restart)
    monkeypatch.setattr(control.authority.helper, 'assert_control_audit', check_audit)
    original_readback = live.ControlLiveReader.readback
    readbacks = 0
    def observed_readback(reader, *args, **kwargs):
        nonlocal readbacks
        readbacks += 1
        name = 'readback-' + str(readbacks)
        events.append(name + '-begin')
        try:
            result = original_readback(reader, *args, **kwargs)
        except AssertionError:
            events.append(name + '-refused')
            raise
        events.append(name + '-completed')
        return result
    monkeypatch.setattr(live.ControlLiveReader, 'readback', observed_readback)
    def surface(*args):
        events.append('surface')
        call = events.count('surface')
        if (failure == 'first-readback' and call == 1) or (failure == 'between-readbacks' and call == 2):
            if call == 1:
                assert 'readback-1-begin' in events and 'readback-1-completed' not in events
            else:
                assert 'readback-1-completed' in events and 'readback-2-begin' not in events
            append()
            events.append('surface-injected')
    def popen(*args, **kwargs):
        path = witness / 'control-restart.jsonl'
        path.write_bytes(b'')
        path.chmod(0o600)
        def terminate():
            events.append('terminate')
            if failure == 'terminate-append':
                append()
        def wait(*, timeout):
            assert timeout == 10
            events.append('wait')
            if failure == 'wait-append':
                append()
            if failure == 'witness-evidence':
                path.chmod(0o644)
            if failure == 'final-event':
                (worker.directory / 'resumption-event.json').write_bytes(b'{}')
            elif failure == 'final-boot':
                observed_boot['pid1_start_tick'] = '300'
            elif failure == 'final-epoch':
                from docassemble_executor.admission import Admission
                admission = Admission(control.paths.state_dir)
                admission.prepare(); admission.open(consumers=True)
            elif failure == 'final-roles':
                monkeypatch.setattr(live, 'process_identities', lambda paths: {})
            elif failure == 'final-journal':
                control.paths.journal_file.write_bytes(b'{}')
            elif failure in ('final-ownership', 'final-receipt', 'final-environment', 'final-host'):
                from sqlalchemy import update
                tables = control.authority.tables
                with control.authority.engine.begin() as connection:
                    if failure == 'final-ownership':
                        connection.execute(update(tables['package_identity']).values(owner_id='foreign'))
                    elif failure == 'final-receipt':
                        record = deepcopy(connection.execute(sql_select(tables['installation_attempt'])).mappings().one()['record'])
                        record['terminal']['child_safe'] = False
                        connection.execute(update(tables['installation_attempt']).values(record=record))
                    elif failure == 'final-environment':
                        connection.execute(update(tables['environment_state']).values(runtime_generation=6))
                    else:
                        connection.execute(update(tables['host_environment']).values(id='foreign'))
            elif failure == 'final-local':
                from docassemble_executor.state import _atomic_write_json
                status = json.loads(control.paths.status_file.read_text())
                status['normal_ready'] = False
                _atomic_write_json(control.paths.status_file, status)
            elif failure == 'final-http':
                final_http[0] = True
            elif failure == 'final-zip':
                (tmp_path / 'Scratch26.zip').write_bytes(b'foreign')
            elif failure == 'final-catalog':
                (control.site / 'active.json').write_text('{}')
            return 1 if failure == 'witness-exit' else 0
        return SimpleNamespace(stdout=io.StringIO('READY\n'), poll=lambda: None, terminate=terminate, wait=wait)
    monkeypatch.setattr(select, 'select', lambda *args: ([True], [], []))
    hostname = tmp_path / 'hostname'
    hostname.write_text(bind['container_id'][:12])
    def path(value):
        return hostname if value == '/etc/hostname' else audit if value == '/var/log/docassemble-uv-invocations.log' else Path(value)
    def forbidden(*args, **kwargs):
        pytest.fail('restart dispatched checkpoint, generator, install or re-apply')
    saved = []
    namespace = proof_functions({'execute', 'main', 'control_readback', 'health', 'snapshot', 'timed', 'breadcrumb', 'control_witness'},
        STAGES=helper.STAGES, TIMING=None, WITNESS_FILE=None, ROOT=tmp_path, WITNESS=witness, SITE=control.site,
        AUDIT=control.authority.helper.AUDIT, read_audit=control.authority.helper.read_audit,
        DESCRIPTOR=Path(os.environ['DA_QUALIFIED_IMAGE_BASELINE']), STORE=Path(os.environ['DA_DURABLE_WORK_STORE']),
        __file__=str(PROOF), cleanup_session_credentials=lambda: None, Path=path, os=os, re=re, json=json, sys=sys, hashlib=hashlib,
        sha=helper.sha, private_read=helper.private_read, json_response_payload=json_response_payload,
        source_sha256=helper.source_sha256, nullcontext=nullcontext, ExitStack=ExitStack, ControlTiming=lambda _: nullcontext(),
        ControlHandoff=lambda binding, stage: helper.ControlHandoff(binding, stage, private), ControlLiveReader=live.ControlLiveReader,
        subprocess=SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE),
        IDENTITIES=('request_id', 'candidate_id', 'result_digest', 'attempt_id', 'revision_id'),
        ExecutorPaths=SimpleNamespace(from_env=lambda: paths), database=lambda: (control.authority.engine, 'proof_'),
        Preparation=lambda *args: control.authority.service, session=lambda _: (authenticated_http, API_KEY, 'read'),
        assert_control_authority=control.authority.helper.assert_control_authority, assert_control_audit=check_audit,
        assert_qualified_overlay_isolated=lambda *args: events.append('isolation'), assert_qualified_overlay_surface=surface,
        inspect_environment=lambda _: {'docassemble-scratch26': '1'}, inspect_material=lambda _: {}, select=sql_select, text=text,
        qualified_checkpoint=forbidden, generator=forbidden, run=forbidden, install_qualified_overlay=forbidden,
        save=lambda name, value: saved.append((name, value)))
    from playground_control_event_wip_fixture import event_proof_functions
    event_proof_functions(namespace, PROOF.read_text())
    if failure == 'none':
        namespace['execute']('control-restart', bind)
    else:
        with pytest.raises(AssertionError):
            namespace['execute']('control-restart', bind)
    completion = private / bind['run_id'] / 'resumption-complete.json'
    assert completion.exists() is (failure == 'none')
    assert any(name == 'control-resumption-result.json' for name, _ in saved) is (failure == 'none')
    assert helper.canonical(proof) == immutable
    assert (private / bind['run_id'] / 'checkpoint-complete.json').read_bytes() == predecessor
    assert events.index('terminate') < events.index('wait')
    readback_order = [name for name in events if name.startswith('readback-') or name == 'surface-injected']
    if failure == 'between-readbacks':
        assert readback_order == ['readback-1-begin', 'readback-1-completed', 'surface-injected',
                                  'readback-2-begin', 'readback-2-refused']
        assert events.count('surface') == 2
    elif failure == 'first-readback':
        assert readback_order == ['readback-1-begin', 'surface-injected', 'readback-1-refused']
        assert events.count('surface') == 1
    else:
        assert readback_order == ['readback-1-begin', 'readback-1-completed', 'readback-2-begin', 'readback-2-completed']
    if failure == 'none':
        assert events[-3:] == ['terminate', 'wait', 'audit']
        assert events.count('isolation') == events.count('surface') == 3
    else:
        assert events[-1] == 'wait'
    if completion.exists():
        assert helper.canonical(json.loads(completion.read_bytes())['proof']) == immutable
    else:
        with pytest.raises(FileExistsError):
            namespace['execute']('control-restart', bind)


@pytest.mark.parametrize('append', [False, True])
def test_control_checkpoint_final_audit_remains_exact_after_witness_wait(authority, tmp_path, monkeypatch, append):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_handoff as helper
    bind = dict(binding(), source_sha256=helper.source_sha256(PROOF.parent),
                zip_sha256=authority.expected['original_zip_sha256'])
    proof = {'authority': authority.expected, 'overlay_catalog': overlay_catalog()}
    witness = tmp_path / 'witness'
    witness.mkdir(mode=0o700)
    retained = witness / 'control.jsonl'
    retained.write_text(json.dumps(observation(tmp_path / 'site')) + '\n')
    retained.chmod(0o600)
    with helper.ControlHandoff(bind, 'control', tmp_path / 'private') as handoff:
        handoff.complete(proof, {'exit': 0, 'sha256': helper.sha(retained.read_bytes())})
    hostname = tmp_path / 'hostname'
    hostname.write_text(bind['container_id'][:12])
    def path(value):
        return hostname if value == '/etc/hostname' else Path(value)
    events = []
    def popen(*args, **kwargs):
        current = witness / 'control-checkpoint.jsonl'
        current.write_bytes(b'')
        current.chmod(0o600)
        def wait(*, timeout):
            events.append('wait')
            if append:
                with authority.helper.AUDIT.open('ab') as audit:
                    audit.write(b'0\t--version\n')
            return 0
        return SimpleNamespace(stdout=io.StringIO('READY\n'), poll=lambda: None, terminate=lambda: None, wait=wait)
    def audit(expected=None, *, restart=False):
        assert restart is False
        events.append('audit')
        return authority.helper.assert_control_audit(expected, restart=restart)
    monkeypatch.setattr(select, 'select', lambda *args: ([True], [], []))
    namespace = proof_functions({'execute', 'timed', 'breadcrumb', 'control_witness'}, STAGES=helper.STAGES, TIMING=None,
        WITNESS_FILE=None, ROOT=tmp_path, WITNESS=witness, SITE=tmp_path / 'site', __file__=str(PROOF), cleanup_session_credentials=lambda: None, Path=path,
        re=re, json=json, sys=sys, sha=helper.sha, private_read=helper.private_read,
        source_sha256=helper.source_sha256, nullcontext=nullcontext, ExitStack=ExitStack, ControlTiming=lambda _: nullcontext(),
        ControlHandoff=lambda binding, stage: helper.ControlHandoff(binding, stage, tmp_path / 'private'),
        subprocess=SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE), assert_control_audit=audit,
        main=lambda *args: (proof, None, None), save=lambda *args: None)
    if append:
        with pytest.raises(AssertionError):
            namespace['execute']('control-checkpoint', bind)
    else:
        namespace['execute']('control-checkpoint', bind)
    assert events == ['wait', 'audit']
    assert (tmp_path / 'private' / bind['run_id'] / 'checkpoint-complete.json').exists() is not append
