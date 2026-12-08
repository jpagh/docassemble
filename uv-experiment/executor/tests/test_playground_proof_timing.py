"""Actual-source control timeout breadcrumbs, stack lifecycle and failed copies."""
import ast
import errno
import hashlib
import http.cookiejar
import io
import json
import re
import select
import subprocess
import sys
import time
import urllib.request
from contextlib import ExitStack, nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from playground_overlay_fixture import ROOT

PROOF = ROOT / 'uv-experiment/preparation/playground_install_proof.py'
TIMING = ROOT / 'uv-experiment/preparation/playground_proof_timing.py'
RUNNER = ROOT / 'uv-experiment/run-playground-install-proof.py'
SECRET = 'TOKEN SECRET COOKIE /private/user/path password=do-not-record'


def source_module(path):
    module = ModuleType('source_test')
    module.__file__ = str(path)
    exec(compile(path.read_text(), str(path), 'exec'), module.__dict__)
    return module


def proof_functions(names, **namespace):
    if 'execute' in names:
        namespace.setdefault('cleanup_session_credentials', lambda: None)
    nodes = [node for node in ast.parse(PROOF.read_text()).body
             if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in nodes} == set(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(PROOF), 'exec'), namespace)
    return namespace


def records(directory):
    return [json.loads(line) for line in (directory / 'timing.jsonl').read_text().splitlines()]


def timing_helper(tmp_path, monkeypatch):
    helper = source_module(TIMING)
    calls = []
    monkeypatch.setattr(helper.faulthandler, 'dump_traceback_later',
                        lambda seconds, **kwargs: calls.append(('arm', seconds, kwargs)))
    monkeypatch.setattr(helper.faulthandler, 'cancel_dump_traceback_later', lambda: calls.append(('cancel',)))
    timing = helper.ControlTiming(tmp_path / 'diagnostics')
    return helper, timing, calls


def test_control_timing_fixed_labels_bounded_flushed_private_and_no_secret_output(tmp_path, monkeypatch):
    helper, timing, calls = timing_helper(tmp_path, monkeypatch)
    with timing:
        timing.witness = SimpleNamespace(poll=lambda: -15)
        timing.record('sign-in-post', success=False)
        with pytest.raises(AssertionError):
            timing.record(SECRET)
        with pytest.raises(RuntimeError, match='TOKEN'):
            with timing.span('checkpoint-capture'):
                raise RuntimeError(SECRET)
        # Read while open: records have actually been flushed, not deferred to close.
        assert records(timing.directory)[1]['success'] is False
        for _ in range(helper.MAX_RECORDS * 2):
            timing.record('checkpoint-entry')
    rows = records(timing.directory)
    assert len(rows) == helper.MAX_RECORDS and rows[-1]['label'] == 'records-truncated'
    assert rows[2]['event'] == 'begin' and rows[3]['event'] == 'error'
    assert rows[3]['duration_seconds'] >= 0 and rows[3]['witness_exit'] == -15
    assert not any(secret in (timing.directory / 'timing.jsonl').read_text()
                   for secret in SECRET.split())
    assert [row['elapsed_seconds'] for row in rows] == sorted(row['elapsed_seconds'] for row in rows)
    assert timing.directory.stat().st_mode & 0o777 == 0o700
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in timing.directory.iterdir())
    assert timing.stack.closed and timing.log.closed
    assert calls[0][1] == 540 and calls[0][2]['repeat'] is False and calls[0][2]['exit'] is False
    assert calls[-1] == ('cancel',)


@pytest.mark.parametrize('failure', ['log-open', 'open', 'arm', 'mkdir', 'chmod'])
def test_control_timing_setup_failure_keeps_body_and_closes_files_and_timer(tmp_path, monkeypatch, failure):
    helper, timing, calls = timing_helper(tmp_path, monkeypatch)
    if failure in ('log-open', 'open'):
        original = timing._open
        def open_file(name):
            if name == ('timing.jsonl' if failure == 'log-open' else 'stack.log'):
                raise OSError('test diagnostic open failure')
            return original(name)
        monkeypatch.setattr(timing, '_open', open_file)
    elif failure == 'arm':
        def arm(*args, **kwargs):
            raise RuntimeError('test arm failure')
        monkeypatch.setattr(helper.faulthandler, 'dump_traceback_later', arm)
    else:
        def fail(*args, **kwargs):
            raise OSError('test diagnostic directory failure')
        monkeypatch.setattr(Path, failure, fail)
    body_calls = []
    with timing:
        timing.record('checkpoint-entry')
        with timing.span('checkpoint-capture'):
            body_calls.append('core body')
    assert body_calls == ['core body']
    assert timing.log is None or timing.log.closed
    assert timing.stack is None or timing.stack.closed
    assert calls[-1] == ('cancel',)


@pytest.mark.parametrize('operation', ['fchmod', 'fdopen'])
@pytest.mark.parametrize('failed_file', ['timing.jsonl', 'stack.log'])
def test_control_timing_setup_transfer_failure_closes_every_raw_descriptor(
        tmp_path, monkeypatch, operation, failed_file):
    helper, timing, calls = timing_helper(tmp_path, monkeypatch)
    original_open = helper.os.open
    original_operation = getattr(helper.os, operation)
    raw_fds = []
    failed_fds = []
    def open_file(path, *args, **kwargs):
        fd = original_open(path, *args, **kwargs)
        raw_fds.append(fd)
        if Path(path).name == failed_file:
            failed_fds.append(fd)
        return fd
    def fail_transfer(fd, *args, **kwargs):
        if fd in failed_fds:
            raise OSError('test descriptor ownership transfer failure')
        return original_operation(fd, *args, **kwargs)
    monkeypatch.setattr(helper.os, 'open', open_file)
    monkeypatch.setattr(helper.os, operation, fail_transfer)
    body_calls = []
    with timing, timing.span('checkpoint-capture'):
        body_calls.append('core body')
    assert body_calls == ['core body'] and failed_fds
    try:
        for fd in raw_fds:
            with pytest.raises(OSError) as error:
                helper.os.fstat(fd)
            assert error.value.errno == errno.EBADF
    finally:
        # Keep the failing pre-fix regression itself from leaking native FDs.
        for fd in raw_fds:
            try:
                helper.os.close(fd)
            except OSError:
                pass
    assert timing.log is None or timing.log.closed
    assert timing.stack is None or timing.stack.closed
    assert calls[-1] == ('cancel',)


def test_sign_in_post_403_refuses_browser_authentication_and_records_fixed_failure(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    from playground_browser_session import BrowserRedirects, authenticate_browser
    _, timing, _ = timing_helper(tmp_path, monkeypatch)
    responses = iter([(200, '<input name="csrf_token" value="TOKEN"><input name="next" value="/package_preview">'), (403, SECRET)])
    def open_request(*args, **kwargs):
        code, body = next(responses)
        class Response:
            def geturl(self): return 'http://127.0.0.1/user/sign-in'
            def read(self, limit=None): return body.encode() if limit is None else body.encode()[:limit]
            def __enter__(self): return self
            def __exit__(self, *_): pass
        response = Response()
        response.code = code
        return response
    monkeypatch.setattr(urllib.request, 'build_opener', lambda *args: SimpleNamespace(open=open_request))
    namespace = proof_functions({'session', 'redacted_body', 'breadcrumb'}, TIMING=timing,
        http=http, urllib=urllib, re=re, json=json, uuid=__import__('uuid'), ROOT=tmp_path,
        BrowserRedirects=BrowserRedirects, authenticate_browser=authenticate_browser,
        run=lambda _: pytest.fail('failed browser sign-in created API credentials'))
    with timing, pytest.raises(AssertionError, match='browser sign-in terminal request refused'):
        namespace['session'](SimpleNamespace(runtime_venv=tmp_path))
    row, = [row for row in records(timing.directory) if row['label'] == 'sign-in-post']
    assert row['success'] is False
    assert not any(secret in (timing.directory / 'timing.jsonl').read_text() for secret in SECRET.split())


@pytest.mark.parametrize('failed_part', [None, 'bundles', 'material'])
def test_checkpoint_entry_precedes_real_snapshot_subphases_and_drain(tmp_path, monkeypatch, failed_part):
    _, timing, _ = timing_helper(tmp_path, monkeypatch)
    bundles = tmp_path / 'bundles'
    bundles.mkdir()
    bundle = bundles / 'one.whl'
    bundle.write_text(SECRET)
    manifest, audit = tmp_path / 'manifest', tmp_path / 'audit'
    manifest.write_text(SECRET)
    audit.write_text(SECRET)
    paths = SimpleNamespace(bundles_dir=bundles, runtime_venv=tmp_path / 'venv', manifest_file=manifest)
    queried = []
    connection = SimpleNamespace(execute=lambda query: queried.append(query) or
                                 SimpleNamespace(mappings=lambda: [{'value': SECRET}]))
    engine = SimpleNamespace(connect=lambda: nullcontext(connection))
    service = SimpleNamespace(tables={'environment_state': 'state'})
    def material(_):
        if failed_part == 'material':
            raise RuntimeError(SECRET)
        return {'file': SECRET}
    original_read = Path.read_bytes
    def read_bytes(path):
        if failed_part == 'bundles' and path == bundle:
            raise RuntimeError(SECRET)
        return original_read(path)
    monkeypatch.setattr(Path, 'read_bytes', read_bytes)
    namespace = proof_functions({'timed', 'breadcrumb', 'snapshot', 'qualified_checkpoint'},
        TIMING=timing, nullcontext=nullcontext, ExitStack=ExitStack, hashlib=hashlib,
        Path=lambda path: audit if path == '/var/log/docassemble-uv-invocations.log' else Path(path),
        select=lambda table: table, text=lambda query: query,
        AUDIT=audit, read_audit=lambda path: path.read_bytes(),
        inspect_environment=lambda _: {'core': SECRET}, inspect_material=material)
    with timing:
        if failed_part is not None:
            with pytest.raises(RuntimeError):
                namespace['qualified_checkpoint'](engine, 'secret-prefix_', paths, service, None, None, {'applied': {'revision_id': 'revision'}}, None)
        else:
            namespace['breadcrumb']('checkpoint-entry')
            snapshot = namespace['snapshot'](engine, 'secret-prefix_', paths, service, 'checkpoint-before')
            assert snapshot['bundle_hashes'] == {str(bundle): hashlib.sha256(bundle.read_bytes()).hexdigest()}
            assert snapshot['manifest'] == snapshot['managed_audit'] == SECRET
            bundle.write_text('mutated bytes')
            changed = namespace['snapshot'](engine, 'secret-prefix_', paths, service, 'checkpoint-after')
            assert changed['bundle_hashes'] != snapshot['bundle_hashes']
    rows = records(timing.directory)
    labels = [(row['label'], row['event']) for row in rows]
    assert labels.index(('checkpoint-entry', 'point')) < labels.index(('snapshot-checkpoint-before-all', 'begin'))
    parts = ['rows', 'bundles', 'inventory', 'material', 'manifest', 'audit']
    if failed_part:
        parts = parts[:parts.index(failed_part) + 1]
    begins = [labels.index(('snapshot-checkpoint-before-' + part, 'begin')) for part in parts]
    assert begins == sorted(begins)
    assert not any('drain' in label for label, _ in labels)
    assert all(row['duration_seconds'] >= 0 for row in rows if 'duration_seconds' in row)
    assert not any(secret in (timing.directory / 'timing.jsonl').read_text() for secret in SECRET.split())
    assert len(queried) == (6 if failed_part is None else 3)


def test_actual_native_stack_sample_is_one_shot_without_locals_and_cancelled(tmp_path, monkeypatch):
    helper = source_module(TIMING)
    # Shorten only the source-loaded test copy; production remains 540 seconds.
    helper.ControlTiming.__enter__.__globals__['STACK_AFTER_SECONDS'] = 0.01
    timing = helper.ControlTiming(tmp_path / 'diagnostics')
    bundles = tmp_path / 'bundles'
    bundles.mkdir()
    bundle = bundles / 'one.whl'
    bundle.write_text(SECRET)
    manifest = tmp_path / 'manifest'
    manifest.write_text(SECRET)
    paths = SimpleNamespace(bundles_dir=bundles, runtime_venv=tmp_path, manifest_file=manifest)
    connection = SimpleNamespace(execute=lambda _: SimpleNamespace(mappings=lambda: []))
    connections = 0
    def connect():
        nonlocal connections
        connections += 1
        if connections == 2:
            raise RuntimeError('test stop before lock/drain')
        return nullcontext(connection)
    original_read = Path.read_bytes
    def read_bytes(path):
        local_secret = SECRET
        if path == bundle:
            time.sleep(0.08)  # Bounded native pause at the actual snapshot read seam.
        assert local_secret == SECRET
        return original_read(path)
    monkeypatch.setattr(Path, 'read_bytes', read_bytes)
    namespace = proof_functions({'timed', 'breadcrumb', 'snapshot', 'qualified_checkpoint'},
        TIMING=timing, nullcontext=nullcontext, hashlib=hashlib, select=lambda table: table,
        text=lambda query: query, Path=lambda _: manifest,
        AUDIT=manifest, read_audit=lambda path: path.read_bytes(),
        inspect_environment=lambda _: {}, inspect_material=lambda _: {})
    with pytest.raises(RuntimeError, match='stop before lock/drain'):
        with timing:
            namespace['qualified_checkpoint'](SimpleNamespace(connect=connect), '', paths,
                                               SimpleNamespace(tables={}), None, None, {'applied': {'revision_id': 'revision'}}, None)
    stack = (timing.directory / 'stack.log').read_text()
    assert stack.count('Timeout (') == 1
    assert 'snapshot' in stack and 'qualified_checkpoint' in stack and 'read_bytes' in stack
    assert SECRET not in stack and 'local_secret' not in stack
    assert timing.stack.closed and timing.log.closed
    assert records(timing.directory)[-1]['label'] == 'stack-cancelled'
    time.sleep(0.03)
    assert (timing.directory / 'stack.log').read_text() == stack


@pytest.mark.parametrize('failure', ['body', 'ready', 'exit', 'start'])
def test_execute_keeps_witness_ready_exit_checks_and_diagnostic_cleanup(tmp_path, monkeypatch, failure):
    helper, timing, calls = timing_helper(tmp_path, monkeypatch)
    witness_events = []
    code = None
    def poll():
        return code
    def wait(*, timeout):
        nonlocal code
        assert timeout == 10
        witness_events.append('wait')
        code = 1 if failure == 'exit' else 0
        return code
    witness = SimpleNamespace(stdout=io.StringIO('NOT-READY\n' if failure == 'ready' else 'READY\n'),
        poll=poll, terminate=lambda: witness_events.append('terminate'), wait=wait)
    def popen(*args, **kwargs):
        if failure == 'start':
            raise OSError('test start failure')
        return witness
    monkeypatch.setattr(select, 'select', lambda *args: [True])
    def main(stage):
        witness_events.append('main')
        if failure == 'body':
            raise RuntimeError(SECRET)
    namespace = proof_functions({'timed', 'breadcrumb', 'execute'}, TIMING=None, WITNESS_FILE=None, STAGES={},
        ControlTiming=lambda _: timing, nullcontext=nullcontext, ROOT=tmp_path,
        WITNESS=tmp_path / 'witness', sys=sys, Path=Path, __file__=str(PROOF),
        subprocess=SimpleNamespace(Popen=popen, PIPE=subprocess.PIPE), main=main)
    exception = OSError if failure == 'start' else RuntimeError if failure == 'body' else AssertionError
    with pytest.raises(exception):
        namespace['execute']('control')
    assert namespace['TIMING'] is None and timing.stack.closed and timing.log.closed
    assert calls[-1] == ('cancel',)
    if failure != 'start':
        assert witness_events[-2:] == ['terminate', 'wait']
        rows = records(timing.directory)
        assert rows[-2]['event'] == 'error' and rows[-1]['label'] == 'stack-cancelled'
        assert rows[-1]['witness_exit'] == (1 if failure == 'exit' else 0)
        assert ('main' in witness_events) is (failure != 'ready')


class FailingDiagnosticLog:
    def __init__(self, stream, label, event, operation):
        self.stream = stream
        self.target = (label, event)
        self.operation = operation
        self.current = None
        self.injected = False

    def fail(self, operation):
        if self.operation == operation and (self.injected or self.current == self.target):
            self.injected = True
            raise OSError('test diagnostic sink failure')

    def write(self, text):
        row = json.loads(text)
        self.current = (row['label'], row['event'])
        self.fail('write')
        return self.stream.write(text)

    def flush(self):
        self.fail('flush')
        self.stream.flush()

    def close(self):
        self.stream.close()

    @property
    def closed(self):
        return self.stream.closed


@pytest.mark.parametrize('operation', ['write', 'flush'])
@pytest.mark.parametrize('label,event,failure', [
    ('stack-armed', 'point', None), ('stage', 'begin', None),
    ('witness-started', 'point', None), ('witness-ready', 'point', None),
    ('witness-stop', 'point', None), ('witness-stop', 'point', 'body'),
    ('witness-stop', 'point', 'exit'), ('witness-stop', 'point', 'ready'),
    ('witness-wait', 'begin', None), ('witness-wait', 'begin', 'body'),
    ('witness-wait', 'begin', 'exit'), ('witness-wait', 'begin', 'ready'),
    ('witness-wait', 'end', None), ('witness-wait', 'error', 'exit'),
    ('stage', 'end', None), ('stage', 'error', 'body'),
    ('stack-cancelled', 'point', None), ('stack-cancelled', 'point', 'body'),
    ('stack-cancelled', 'point', 'exit'),
])
def test_execute_diagnostic_sink_failure_cannot_gate_body_or_witness_finalization(
        tmp_path, monkeypatch, operation, label, event, failure):
    _, timing, calls = timing_helper(tmp_path, monkeypatch)
    original_open = timing._open
    logs = []
    def open_file(name):
        stream = original_open(name)
        if name == 'timing.jsonl':
            stream = FailingDiagnosticLog(stream, label, event, operation)
            logs.append(stream)
        return stream
    monkeypatch.setattr(timing, '_open', open_file)
    witness_events = []
    code = None
    def wait(*, timeout):
        nonlocal code
        assert timeout == 10
        witness_events.append('wait')
        code = 1 if failure == 'exit' else 0
        return code
    witness = SimpleNamespace(stdout=io.StringIO('NOT-READY\n' if failure == 'ready' else 'READY\n'),
        poll=lambda: code, terminate=lambda: witness_events.append('terminate'), wait=wait)
    monkeypatch.setattr(select, 'select', lambda *args: [True])
    body_error = RuntimeError('original core body failure')
    def main(stage):
        assert stage == 'control'
        witness_events.append('main')
        if failure == 'body':
            raise body_error
    namespace = proof_functions({'timed', 'breadcrumb', 'execute'}, TIMING=None, WITNESS_FILE=None, STAGES={},
        ControlTiming=lambda _: timing, nullcontext=nullcontext, ROOT=tmp_path,
        WITNESS=tmp_path / 'witness', sys=sys, Path=Path, __file__=str(PROOF),
        subprocess=SimpleNamespace(Popen=lambda *args, **kwargs: witness, PIPE=subprocess.PIPE), main=main)
    if failure == 'body':
        with pytest.raises(RuntimeError) as error:
            namespace['execute']('control')
        assert error.value is body_error
    elif failure in ('exit', 'ready'):
        with pytest.raises(AssertionError, match='root exec witness ' + ('failed' if failure == 'exit' else 'unavailable')):
            namespace['execute']('control')
    else:
        namespace['execute']('control')
    assert logs[0].injected
    assert witness_events == ([] if failure == 'ready' else ['main']) + ['terminate', 'wait']
    assert code == (1 if failure == 'exit' else 0)
    assert namespace['TIMING'] is None and timing.stack.closed and timing.log.closed
    assert calls[-1] == ('cancel',)


@pytest.mark.parametrize('body_failure', [False, True])
def test_control_timing_close_failures_do_not_replace_body_or_skip_other_file(tmp_path, monkeypatch, body_failure):
    _, timing, calls = timing_helper(tmp_path, monkeypatch)
    original_open = timing._open
    closed = []
    class CloseFailure:
        def __init__(self, stream, name):
            self.stream, self.name = stream, name

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def close(self):
            self.stream.close()
            closed.append(self.name)
            raise OSError('test close/flush failure')
    monkeypatch.setattr(timing, '_open', lambda name: CloseFailure(original_open(name), name))
    body_error = RuntimeError('original core failure')
    def run():
        with timing:
            if body_failure:
                raise body_error
    if body_failure:
        with pytest.raises(RuntimeError) as error:
            run()
        assert error.value is body_error
    else:
        run()
    assert closed == ['stack.log', 'timing.jsonl']
    assert timing.stack.closed and timing.log.closed and calls[-1] == ('cancel',)


def test_control_timing_cancel_failure_closes_both_files_without_claiming_cancellation(tmp_path, monkeypatch):
    helper, timing, _ = timing_helper(tmp_path, monkeypatch)
    def cancel():
        raise RuntimeError('test timer cancellation failure')
    monkeypatch.setattr(helper.faulthandler, 'cancel_dump_traceback_later', cancel)
    body_error = RuntimeError('original core failure')
    with pytest.raises(RuntimeError) as error, timing:
        raise body_error
    assert error.value is body_error
    assert timing.stack.closed and timing.log.closed
    assert not any(row['label'] == 'stack-cancelled' for row in records(timing.directory))


def test_control_major_timing_spans_follow_source_order_and_both_verifiers_remain():
    tree = ast.parse(PROOF.read_text())
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'main')
    source = ast.unparse(main)
    control = next(node for node in ast.walk(main) if isinstance(node, ast.If) and ast.unparse(node.test) == "stage == 'control'" and 'install_qualified_overlay(' in ast.unparse(node))
    labels = ['overlay-install', 'preparation', 'continuation-publish', 'poll-installation', 'continuation-reconcile']
    installing = ast.unparse(control)
    positions = [installing.index("timed('" + label + "')") for label in labels]
    assert positions == sorted(positions)
    assert source.index("timed('readiness')") < source.index('session(paths)')
    assert source.index("timed('baseline-save')") < source.index("timed('overlay-install')")
    successor = next(node for node in ast.walk(main) if isinstance(node, ast.If) and ast.unparse(node.test) == "stage == 'control-checkpoint'")
    labels = ['post-applied-isolation', 'post-applied-surface', 'post-checkpoint-isolation', 'post-checkpoint-surface']
    positions = [ast.unparse(successor).index("timed('" + label + "')") for label in labels]
    assert positions == sorted(positions)
    execute = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'execute')
    assert ast.unparse(execute).index('handoff.complete(') < ast.unparse(execute).index("timed('final-save')")
    checkpoint = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'qualified_checkpoint')
    source = ast.unparse(checkpoint)
    labels = ['checkpoint-state', 'checkpoint-lock', 'checkpoint-drain-diagnostics', 'checkpoint-capture',
              'checkpoint-verify', 'checkpoint-managed-verify', 'checkpoint-audit', 'checkpoint-restore',
              'checkpoint-health', 'checkpoint-equality']
    positions = [source.index("timed('" + label + "')") for label in labels]
    assert positions == sorted(positions)
    assert source.index('verify_checkpoint(') < source.index('verify_backup(') < source.index('assert_checkpoint_overlay_exclusion(')
    assert "assert after == before" in source


@pytest.mark.parametrize('witness_failure', [None, 'timeout', 'oserror', 'nonzero'])
@pytest.mark.parametrize('proof_timeout', [False, True])
def test_timeout_runner_copies_actual_witness_independently_before_cleanup(tmp_path, monkeypatch, witness_failure, proof_timeout):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment'))
    runner = source_module(RUNNER)
    monkeypatch.setenv('PROOF_EVIDENCE_DIR', str(tmp_path))
    events = []
    witness_source = tmp_path / 'source-witness.jsonl'
    witness_source.write_bytes(b'unchanged pre-existing witness fixture bytes\n')
    witness_source.chmod(0o600)
    runner.wait_for_boot = lambda *args, **kwargs: None
    runner.copy_control_zip = lambda *args: 'd' * 64
    runner.refuse_existing = lambda *args, **kwargs: None
    runner.cleanup = lambda *args, **kwargs: events.append('cleanup')
    runner.capture_boot_diagnostics = lambda *args: events.append(
        'failed-readback' if args[3].endswith('-failed') else 'boot-readback')
    timeout = subprocess.TimeoutExpired(['fixed'], 600, output=b'partial stdout', stderr=b'partial stderr')
    def run(argv, **kwargs):
        assert 0 < kwargs['timeout'] <= 600
        events.append(argv)
        if argv[:2] == ['docker', 'exec'] and argv[-1] == 'control':
            assert kwargs['timeout'] == 600
            raise timeout
        if argv[:2] == ['docker', 'cp'] and '/tmp/playground-root-witness/.' in argv[2]:
            assert kwargs['timeout'] == 15 and kwargs['check'] is False
            if witness_failure == 'timeout':
                raise subprocess.TimeoutExpired(argv, 15)
            if witness_failure == 'oserror':
                raise OSError(SECRET)
            if witness_failure != 'nonzero':
                # Copy existing bytes at the doubled Docker boundary, never create rows.
                copied_file = Path(argv[-1]) / 'control.jsonl'
                copied_file.write_bytes(witness_source.read_bytes())
                copied_file.chmod(0o600)
            return subprocess.CompletedProcess(argv, 7 if witness_failure == 'nonzero' else 0, SECRET, SECRET)
        if argv[:2] == ['docker', 'cp'] and argv[-1] == str(tmp_path / 'control-failed') and proof_timeout:
            raise subprocess.TimeoutExpired(argv, 15)
        if 'tar' in argv:
            import tarfile
            archive = io.BytesIO()
            with tarfile.open(fileobj=archive, mode='w'): pass
            assert '--exclude=terminal-credential.json' in argv and kwargs['text'] is False
            return subprocess.CompletedProcess(argv, 0, archive.getvalue(), b'')
        return subprocess.CompletedProcess(argv, 0, 'b' * 64 if argv[:2] in (['docker', 'run'], ['docker', 'inspect']) else '', '')
    monkeypatch.setattr(runner.subprocess, 'run', run)
    with pytest.raises(subprocess.TimeoutExpired) as error:
        runner.main()
    assert error.value is timeout
    root_copy = next(i for i, event in enumerate(events) if isinstance(event, list) and
                     event[:2] == ['docker', 'cp'] and '/tmp/playground-root-witness/.' in event[2])
    proof_copy = next(i for i, event in enumerate(events) if isinstance(event, list) and
                      event[-1] == str(tmp_path / 'control-failed'))
    assert root_copy < proof_copy < events.index('failed-readback') < events.index('cleanup')
    copied = tmp_path / 'control-failed-root-witness'
    assert copied.stat().st_mode & 0o777 == 0o700
    if witness_failure is None:
        assert (copied / 'control.jsonl').read_bytes() == witness_source.read_bytes()
        assert (copied / 'control.jsonl').stat().st_mode & 0o777 == 0o600
    else:
        assert list(copied.iterdir()) == []
    status = tmp_path / 'control-failed-copy.json'
    result = json.loads(status.read_text())
    assert result['root-witness'] == {'outcome': 'timeout' if witness_failure == 'timeout' else
        'unavailable' if witness_failure == 'oserror' else 'returned',
        'exit': None if witness_failure in ('timeout', 'oserror') else 7 if witness_failure == 'nonzero' else 0}
    assert result['proof']['outcome'] == ('timeout' if proof_timeout else 'returned')
    assert SECRET not in status.read_text() and status.stat().st_mode & 0o777 == 0o600
    assert (tmp_path / 'control.log').read_text() == 'partial stdoutpartial stderr'
