"""Fixed failure literals/stage sites; native doubles are not runtime-image proof."""
import ast
import builtins
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from playground_overlay_fixture import ROOT, load
from test_playground_control_authority import authority
from test_playground_control_runner import (
    DockerBoundary, binding, credentials, fixed_runner, host, credential_api,
)
from docassemble_executor import resumption_capture as producer

PREPARATION = ROOT / 'uv-experiment/preparation'
PROTOCOL = PREPARATION / 'playground_control_diagnostics.py'
SECRET = 'StageObservationSecret1234567890'


def diagnostics():
    return load('fixed_stage_protocol', PROTOCOL)


class HostileRuntimeError(RuntimeError):
    def __str__(self):
        raise AssertionError('exception str inspected')
    def __repr__(self):
        raise AssertionError('exception repr inspected')
    def __getattribute__(self, name):
        raise AssertionError('exception attribute inspected')


@pytest.mark.parametrize('error, expected', [
    (AssertionError(SECRET), 'assertion'), (FileNotFoundError(SECRET), 'file-missing'),
    (PermissionError(SECRET), 'permission'), (ImportError(SECRET, name=SECRET), 'import'),
    (ModuleNotFoundError(SECRET, name=SECRET), 'import'), (RuntimeError(SECRET), 'runtime'),
    (TimeoutError(SECRET), 'timeout'), (subprocess.TimeoutExpired(SECRET, 1, output=SECRET, stderr=SECRET), 'timeout'),
    (ValueError(SECRET), 'other'), (OSError(SECRET), 'other'),
])
def test_playground_control_diagnostics_exact_exception_classes(error, expected):
    assert diagnostics().category(error) == expected


def test_playground_control_diagnostics_hostile_subclass_never_inspected():
    assert diagnostics().category(HostileRuntimeError(SECRET)) == 'other'


@pytest.mark.parametrize('stage', diagnostics().RUNNER_STAGES + diagnostics().RUNTIME_STAGES)
@pytest.mark.parametrize('action', diagnostics().ACTIONS)
def test_playground_control_diagnostics_every_stage_roundtrips_fixed_literals(stage, action):
    d = diagnostics()
    value = d.envelope(action, stage, 'other')
    raw = d.canonical(value)
    assert len(raw) <= d.MAX_DIAGNOSTIC_BYTES
    assert d.parse(raw, action) == value
    assert d.parse(raw.decode(), action) == value
    assert d.parse(raw, action, runtime_only=True) == (value if stage in d.RUNTIME_STAGES else d.unavailable(action))


def malformed_outputs():
    d = diagnostics()
    good = d.envelope('provision', 'import-extensions', 'import')
    outputs = [b'', b'{', b'\xff', b'null', b'[]', b'true', SECRET.encode(),
               SECRET * 100, {'stage': SECRET}, 1, None,
               d.canonical(good) + b'\n', b' ' + d.canonical(good),
               d.canonical(good).replace(b'"version":1', b'"version":1,"version":1')]
    for key in good:
        for bad in (SECRET, None, True, 1.0, [], {}):
            outputs.append(json.dumps(dict(good, **{key: bad}), sort_keys=True, separators=(',', ':')))
    outputs.extend([d.canonical(dict(good, extra=SECRET)),
                    d.canonical(dict(good, action='revoke')),
                    d.canonical(dict(good, stage='Source')),
                    d.canonical(dict(good, category='RuntimeError'))])
    return outputs


@pytest.mark.parametrize('raw', malformed_outputs())
def test_playground_control_diagnostics_rejects_secret_malformed_enums_and_types(raw):
    d = diagnostics()
    assert d.parse(raw, 'provision') == d.unavailable('provision')


@pytest.mark.parametrize('raw', malformed_outputs())
def test_fixed_operation_retains_only_allowlisted_nonzero_output(raw):
    m = host(); retained = []
    def run(*args, **kwargs):
        return subprocess.CompletedProcess([], 1, raw, SECRET)
    with pytest.raises(RuntimeError, match='fixed control provision refused') as refused:
        m.fixed_operation(run, 'control', binding(), 'provision', diagnostic_sink=retained.append)
    assert retained == [m.DIAGNOSTICS.unavailable('provision')]
    assert SECRET not in str(refused.value) + json.dumps(retained)


@pytest.mark.parametrize('error_factory', [lambda: OSError(SECRET), lambda: subprocess.TimeoutExpired('fixed-command', 1, output=SECRET, stderr=SECRET)])
def test_fixed_operation_unavailable_transport_retention_preserves_original_failure(error_factory):
    m = host(); retained = []; error = error_factory()
    def run(*args, **kwargs): raise error
    with pytest.raises(type(error)) as refused:
        m.fixed_operation(run, 'control', binding(), 'provision', diagnostic_sink=retained.append)
    assert refused.value is error and retained == [m.DIAGNOSTICS.unavailable('provision')]
    assert SECRET not in json.dumps(retained)


@pytest.mark.parametrize('category', diagnostics().CATEGORIES)
def test_playground_control_diagnostics_every_category_is_a_fixed_literal(category):
    d = diagnostics(); value = d.envelope('provision', 'transport', category)
    assert d.parse(d.canonical(value), 'provision') == value


def test_fixed_operation_retains_recognized_failure_without_stderr_or_success_changes():
    m = host(); retained = []
    value = m.DIAGNOSTICS.envelope('provision', 'import-extensions', 'import')
    def run(*args, **kwargs):
        return subprocess.CompletedProcess([], 1, m.DIAGNOSTICS.canonical(value).decode(), SECRET)
    with pytest.raises(RuntimeError):
        m.fixed_operation(run, 'control', binding(), 'provision', diagnostic_sink=retained.append)
    assert retained == [value]
    def success(*args, **kwargs):
        return subprocess.CompletedProcess([], 0, '{"provisioned":true}', '')
    assert m.fixed_operation(success, 'control', binding(), 'provision', diagnostic_sink=retained.append) == {'provisioned': True}
    assert retained == [value]


@pytest.mark.parametrize('created', [False, True])
@pytest.mark.parametrize('sink_failure', [False, True])
def test_restart_control_failure_cleanup_actual_booleans_before_export(tmp_path, monkeypatch, created, sink_failure):
    m = host(); external = DockerBoundary(m, 'provision'); preserved = []
    diag = m.DIAGNOSTICS.envelope('provision', 'import-extensions', 'import')
    def run(argv, **kwargs):
        result = external(argv, **kwargs)
        if '-i' in argv:
            action = json.loads(kwargs['input'])['action']
            if action == 'provision':
                result.stdout = m.DIAGNOSTICS.canonical(diag).decode()
                result.stderr = SECRET
            if action == 'revoke':
                result.stdout = producer.canonical({'revoked': True, 'unlinked': True, 'credential_created': created}).decode()
        return result
    write_bytes, write_text = Path.write_bytes, Path.write_text
    def bytes_sink(path, *args, **kwargs):
        if sink_failure and path.name == 'control-fixed-provision-failure.json':
            raise OSError(SECRET)
        return write_bytes(path, *args, **kwargs)
    def text_sink(path, *args, **kwargs):
        if sink_failure and path.name == 'control-credential-cleanup.json':
            raise OSError(SECRET)
        return write_text(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'write_bytes', bytes_sink)
    monkeypatch.setattr(Path, 'write_text', text_sink)
    def preserve(*args, **kwargs):
        assert external.actions == ['inspect', 'arm', 'provision', 'revoke']
        preserved.append(kwargs['private_safe'])
        if not sink_failure:
            record = json.loads((tmp_path / 'control-credential-cleanup.json').read_bytes())
            assert record == {'revocation_and_unlink_confirmed': True, 'local_expiry_is_not_revocation': True,
                              'response': {'revoked': True, 'unlinked': True, 'credential_created': created}}
            assert json.loads((tmp_path / 'control-fixed-provision-failure.json').read_bytes()) == diag
    monkeypatch.setattr(m, 'preserve_failed_stage', preserve)
    with pytest.raises(RuntimeError, match='provision refused'):
        m.restart_control(run, tmp_path, external.binding['container_id'], external.binding, 'image')
    assert preserved == [True] and external.restarts == 0
    assert not (tmp_path / 'control-restart-binding.json').exists()
    assert SECRET not in ''.join(p.read_text() for p in tmp_path.iterdir())


def test_restart_control_failed_cleanup_diagnostic_cannot_enable_export(tmp_path, monkeypatch):
    m = host(); external = DockerBoundary(m, 'revoke'); exports = []
    monkeypatch.setattr(m, 'wait_for_boot', lambda *args, **kwargs: None)
    monkeypatch.setattr(m, 'preserve_failed_stage', lambda *args, **kwargs: exports.append(kwargs['private_safe']))
    with pytest.raises(RuntimeError, match='private exports blocked'):
        m.restart_control(external, tmp_path, external.binding['container_id'], external.binding, 'image')
    assert exports == [False]
    record = json.loads((tmp_path / 'control-credential-cleanup.json').read_bytes())
    assert record['revocation_and_unlink_confirmed'] is False and record['response'] is None


@pytest.mark.parametrize('script', ['playground_control_runner.py', 'playground_control_credentials.py'])
@pytest.mark.parametrize('sink_failure', [False, True])
def test_fixed_entrypoint_failure_only_literal_stdout_and_nonzero(script, sink_failure):
    # A separate native process exercises actual descriptor suppression, including
    # raw fd writes and stderr. Only operation body/verified-loader are doubles.
    body = '''import os,sys,types
from pathlib import Path
path, protocol, secret, sink_failure = sys.argv[1:]
m=types.ModuleType('entrypoint_test')
exec(compile(Path(path).read_bytes(),path,'exec'),m.__dict__)
d=types.ModuleType('verified_diagnostic_double')
exec(compile(Path(protocol).read_bytes(),protocol,'exec'),d.__dict__)
def fail():
 m.DIAGNOSTICS=d;m.ACTION='provision';m.STAGE='source' if path.endswith('runner.py') else 'import-extensions'
 print(secret);sys.stdout.flush();os.write(1,secret.encode());os.write(2,secret.encode())
 if sink_failure=='True':
  original=m.os.write
  def broken(fd,data):
   if fd not in (1,2): raise OSError(secret)
   return original(fd,data)
  m.os.write=broken
 raise ImportError(secret,name=secret)
m.main=fail
raise SystemExit(m.entrypoint())
'''
    result = subprocess.run([sys.executable, '-I', '-B', '-c', body, str(PREPARATION / script), str(PROTOCOL), SECRET, str(sink_failure)], capture_output=True, timeout=10)
    d = diagnostics()
    assert result.returncode == 1 and result.stderr == b''
    stage = 'source' if script.endswith('runner.py') else 'import-extensions'
    assert result.stdout == (b'' if sink_failure else d.canonical(d.envelope('provision', stage, 'import')))
    assert SECRET.encode() not in result.stdout


@pytest.mark.parametrize('script', ['playground_control_runner.py', 'playground_control_credentials.py'])
def test_fixed_entrypoint_success_suppresses_incidental_output_and_keeps_shape(script):
    body = '''import os,sys,types
from pathlib import Path
path,secret=sys.argv[1:]
m=types.ModuleType('success_entrypoint')
exec(compile(Path(path).read_bytes(),path,'exec'),m.__dict__)
def success():
 print(secret);sys.stdout.flush();os.write(1,secret.encode());os.write(2,secret.encode())
 return b'{"provisioned":true}'
m.main=success
raise SystemExit(m.entrypoint())
'''
    result = subprocess.run([sys.executable, '-I', '-B', '-c', body, str(PREPARATION / script), SECRET], capture_output=True, timeout=10)
    assert result.returncode == 0 and result.stdout == b'{"provisioned":true}' and result.stderr == b''


IMPORT_STAGES = {
    'flask': 'import-flask', 'docassemble.webapp.config': 'import-config',
    'docassemble.webapp.extensions': 'import-extensions', 'docassemble.webapp.database': 'import-database',
    'docassemble.webapp.daredis': 'import-redis', 'docassemble.webapp.utils.managed_api_keys': 'import-writer',
    'docassemble.webapp.users.managed': 'import-users', 'docassemble.base.generate_key': 'import-key',
    'docassemble.base.thread_context': 'import-thread', 'docassemble.webapp.utils.logger': 'import-logger',
}


@pytest.mark.parametrize('stage', tuple(IMPORT_STAGES.values()) + ('sql-init', 'api-compile', 'operation', 'origins-publication'))
def test_configured_operation_stage_is_set_before_each_import_and_sql_api_boundary(monkeypatch, stage):
    m = credentials(); observed = []
    def fail(expected):
        assert m.STAGE == expected
        observed.append(expected)
        raise ImportError(SECRET, name=SECRET)
    @contextmanager
    def app_context():
        yield
    app = SimpleNamespace(config={}, app_context=app_context)
    db = SimpleNamespace(init_app=lambda app: fail('sql-init') if stage == 'sql-init' else None, engine=object())
    imports = {name: SimpleNamespace() for name in IMPORT_STAGES}
    imports.update({'flask': SimpleNamespace(Flask=lambda name: app, current_app=app),
                    'docassemble.webapp.config': SimpleNamespace(daconfig={}),
                    'docassemble.webapp.extensions': SimpleNamespace(db=db),
                    'docassemble.webapp.database': SimpleNamespace(alchemy_connect_string='', alchemy_connect_args={}, dbtableprefix=''),
                    'docassemble.webapp.daredis': SimpleNamespace(r=object()),
                    'docassemble.webapp.utils.managed_api_keys': SimpleNamespace(serialized_api_key_writer=object()),
                    'docassemble.base.generate_key': SimpleNamespace(random_alphanumeric=object()),
                    'docassemble.base.thread_context': SimpleNamespace(this_thread=object()),
                    'docassemble.webapp.utils.logger': SimpleNamespace(logmessage=object())})
    def importer(name, *args, **kwargs):
        if name in IMPORT_STAGES:
            assert m.STAGE == IMPORT_STAGES[name]
            if m.STAGE == stage: fail(stage)
            return imports[name]
        return builtins.__import__(name, *args, **kwargs)
    m.__dict__['__builtins__'] = dict(vars(builtins), __import__=importer)
    # Functions retain their creation-time builtins dictionary.
    tree = ast.parse((PREPARATION / 'playground_control_credentials.py').read_bytes())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'configured_operation')
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(PREPARATION / 'playground_control_credentials.py'), 'exec'), m.__dict__)
    monkeypatch.setattr(m, 'checked', lambda *args: b'')
    monkeypatch.setattr(m, 'api_functions', lambda *args: fail('api-compile') if stage == 'api-compile' else {})
    def operation(*args):
        m.STAGE = 'operation'
        if stage == 'operation': fail('operation')
        return {'provisioned': True}
    monkeypatch.setattr(m, 'operate', operation)
    h = SimpleNamespace(_open_directory=lambda *args: fail('origins-publication'))
    with pytest.raises(ImportError):
        m.configured_operation({'action': 'provision', 'credential': {'binding': binding()}}, h, {m.API: '', m.CRYPTO: ''}, {})
    assert observed == [stage] and m.STAGE == stage


@pytest.mark.parametrize('stage', ['authentication-context', 'redis-identity', 'sql-identity', 'issuance', 'context-publication', 'operation'])
def test_operate_stage_before_identity_issuance_initial_context_and_writer(credential_api, monkeypatch, stage):
    w = credential_api; m = w.module
    def fail(expected):
        assert m.STAGE == expected
        raise RuntimeError(SECRET)
    if stage == 'authentication-context':
        monkeypatch.setattr(m, 'fingerprint', lambda *args: fail(stage))
    elif stage == 'redis-identity':
        monkeypatch.setattr(m, 'redis_identity', lambda *args: fail(stage))
    elif stage == 'sql-identity':
        monkeypatch.setattr(m, 'sql_identity', lambda *args: fail(stage))
    elif stage == 'issuance':
        monkeypatch.setattr(m.time, 'monotonic_ns', lambda: fail(stage))
    elif stage == 'context-publication':
        monkeypatch.setattr(m, 'publish_context', lambda *args, **kwargs: fail(stage))
    else:
        w.api['add_api_key'] = lambda *args, **kwargs: fail(stage)
    with pytest.raises(RuntimeError):
        m.operate(w.payload, w.h, w.api)
    assert m.STAGE == stage and not w.records
    assert not (w.directory / 'terminal-credential.json').exists()


@pytest.mark.parametrize('stage', ['admission', 'runtime', 'retained', 'material', 'verify', 'spawn'])
def test_credential_call_stage_set_before_each_guarded_boundary(tmp_path, monkeypatch, stage):
    from docassemble_executor import admission, authority, registry_builder, inventory
    m = fixed_runner(); d = diagnostics(); m.DIAGNOSTICS = d
    seen = []
    def fail(expected):
        assert m.STAGE == expected
        seen.append(expected)
        raise RuntimeError(SECRET)
    @contextmanager
    def lease(self, **kwargs):
        if stage == 'admission': fail('admission')
        yield 7
    class Lock:
        def __init__(self, *args, **kwargs):
            assert m.STAGE == 'runtime'
        def __enter__(self):
            if stage == 'runtime': fail('runtime')
            return 8
        def __exit__(self, *args):
            return False
    monkeypatch.setattr(admission.Admission, 'lease', lease)
    monkeypatch.setattr(authority, 'RuntimeLock', Lock)
    monkeypatch.setattr(authority, 'guarded_popen', lambda *args, **kwargs: fail('spawn'))
    monkeypatch.setattr(registry_builder, 'verify_retained', lambda *args: fail('retained') if stage == 'retained' else None)
    retained = SimpleNamespace(retained_read=lambda *args: fail('material') if stage == 'material' else b'{}')
    monkeypatch.setitem(sys.modules, 'playground_control_retained', retained)
    monkeypatch.setattr(inventory, 'verify_environment', lambda *args: fail('verify') if stage == 'verify' else SimpleNamespace(ok=True))
    monkeypatch.setenv('DA_DURABLE_WORK_STORE', str(tmp_path))
    original = {'published_bundle': {'digest': 'a' * 64}, 'receipt': {'inventory': {}}}
    paths = SimpleNamespace(state_dir=tmp_path, runtime_venv=Path('/fixed/runtime'))
    with pytest.raises(RuntimeError):
        m.credential_call(paths, producer, {'action': 'provision'}, provision=True, original=original)
    assert seen == [stage] and m.STAGE == stage


@pytest.mark.parametrize('raw', [b'', b'{', SECRET.encode(), diagnostics().canonical(diagnostics().envelope('revoke', 'import-extensions', 'import')), SECRET.encode() * 20])
def test_credential_call_native_nonzero_child_observation_is_bounded_and_reaped(tmp_path, monkeypatch, raw):
    from docassemble_executor import authority
    from docassemble_executor.admission import Admission
    Admission(tmp_path).close('cleanup only')
    before = (tmp_path / 'admission.json').read_bytes()
    m = fixed_runner(); d = diagnostics(); m.DIAGNOSTICS = d
    original = authority.guarded_popen; children = []
    def spawn(argv, fd, **kwargs):
        assert m.STAGE == 'spawn' and kwargs['stderr'] is subprocess.DEVNULL
        body = 'import os,sys;sys.stdin.buffer.read();os.write(1,bytes.fromhex(sys.argv[1]));os.write(2,sys.argv[2].encode());raise SystemExit(1)'
        child = original([sys.executable, '-I', '-B', '-c', body, raw.hex(), SECRET], fd, **kwargs)
        children.append(child)
        return child
    monkeypatch.setattr(authority, 'guarded_popen', spawn)
    paths = SimpleNamespace(state_dir=tmp_path, runtime_venv=Path('/fixed/runtime'))
    with pytest.raises(AssertionError, match='credential helper refused'):
        m.credential_call(paths, producer, {'action': 'revoke'}, provision=False)
    assert m.STAGE == 'transport' and m.FAILURE == d.parse(raw, 'revoke', runtime_only=True)
    assert SECRET not in json.dumps(m.FAILURE)
    assert children[0].poll() is not None and not Path('/proc/' + str(children[0].pid)).exists()
    assert (tmp_path / 'admission.json').read_bytes() == before


@pytest.mark.parametrize('failure', ['missing', 'tampered', 'symlink', 'writable'])
@pytest.mark.skipif(os.geteuid() != 0, reason='actual fixed diagnostic root metadata')
def test_runtime_diagnostic_bootstrap_never_executes_missing_or_tampered_source(tmp_path, monkeypatch, failure):
    m = credentials(); h = load('diagnostic_handoff', PREPARATION / 'playground_control_handoff.py')
    monkeypatch.setattr(m, 'CODE', tmp_path)
    source = tmp_path / PROTOCOL.name
    foreign = ('raise RuntimeError(' + repr(SECRET) + ')').encode()
    if failure == 'tampered': source.write_bytes(foreign)
    elif failure == 'symlink':
        target = tmp_path / 'foreign'; target.write_bytes(foreign); source.symlink_to(target)
    elif failure == 'writable':
        source.write_bytes(PROTOCOL.read_bytes()); source.chmod(0o666)
    with pytest.raises((AssertionError, FileNotFoundError, OSError)):
        m.diagnostic_source(h, hashlib.sha256(PROTOCOL.read_bytes()).hexdigest())
    assert m.DIAGNOSTICS is None


def test_fixed_runner_chain_and_source_stage_sites_and_exact_source_inventory():
    m = fixed_runner(); d = diagnostics()
    def refuse(*args):
        assert m.STAGE == 'chain'
        raise AssertionError(SECRET)
    with pytest.raises(AssertionError):
        m.handle({'binding': binding(), 'action': 'provision'}, producer, SimpleNamespace(validate_binding=refuse), None, {})
    tree = ast.parse((PREPARATION / 'playground_control_runner.py').read_bytes())
    main = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'main')
    text = ast.unparse(main)
    assert text.index('sources = verify_tooling') < text.index("DIAGNOSTICS = types.ModuleType")
    from docassemble_executor.resumption_sources import SOURCE_PATHS
    assert 'uv-experiment/preparation/playground_control_diagnostics.py' in SOURCE_PATHS
    h = load('diagnostic_inventory_handoff', PREPARATION / 'playground_control_handoff.py')
    manifest = h.producer_source_manifest(PREPARATION)
    assert manifest['uv-experiment/preparation/playground_control_diagnostics.py'] == hashlib.sha256(PROTOCOL.read_bytes()).hexdigest()
    assert m.STAGE == 'chain' and set(d.RUNNER_STAGES) == {'chain', 'source', 'admission', 'runtime', 'retained', 'material', 'verify', 'spawn', 'transport'}
    dockerfile = (ROOT / 'uv-experiment/fixture/Dockerfile').read_text()
    assert 'uv-experiment/preparation/playground_control_diagnostics.py \\\n' in dockerfile


@pytest.mark.parametrize('failure', ['missing', 'tampered'])
def test_fixed_runner_source_failure_precedes_any_diagnostic_execution(tmp_path, monkeypatch, failure):
    m = fixed_runner(); executed = []
    monkeypatch.setattr(m.os, 'geteuid', lambda: 0)  # Root origin only is doubled.
    monkeypatch.setattr(m, 'source_loaders', lambda: None)
    monkeypatch.setattr(m.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(producer.canonical({'action': 'provision', 'binding': binding()}))))
    monkeypatch.setattr(producer, 'trusted_bytes', lambda *args, **kwargs: producer.canonical({'producer_sources': {}}))
    def verify(*args):
        assert m.STAGE == 'source' and m.DIAGNOSTICS is None
        if failure == 'missing': raise FileNotFoundError(SECRET)
        raise AssertionError(SECRET)
    monkeypatch.setattr(m, 'verify_tooling', verify)
    monkeypatch.setattr(m, 'dependencies', lambda *args: executed.append('dependencies'))
    with pytest.raises((FileNotFoundError, AssertionError)):
        m.main()
    assert not executed and m.DIAGNOSTICS is None and m.ACTION == 'provision'


@pytest.mark.parametrize('stage', ['source-loader', 'config'])
def test_runtime_main_source_loader_and_config_stage_before_operation(monkeypatch, stage):
    m = credentials()
    monkeypatch.setattr(m.os, 'geteuid', lambda: 0)
    payload = {'action': 'provision', 'sources': {'uv-experiment/preparation/playground_control_handoff.py': '',
                                               'uv-experiment/preparation/playground_control_diagnostics.py': ''},
               'runtime_root': '/fixed/runtime', 'runtime_material': {}}
    monkeypatch.setattr(m.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(m.canonical(payload))))
    monkeypatch.setattr(m, 'checked', lambda *args: (PREPARATION / 'playground_control_handoff.py').read_bytes())  # Source metadata only doubled.
    monkeypatch.setattr(m, 'diagnostic_source', lambda *args: PROTOCOL.read_bytes())
    def fail(expected):
        assert m.STAGE == expected and m.DIAGNOSTICS is not None
        raise RuntimeError(SECRET)
    monkeypatch.setattr(m, 'runtime_source_loaders', lambda *args: fail('source-loader') if stage == 'source-loader' else {})
    @contextmanager
    def config(*args):
        fail('config')
        yield
    monkeypatch.setattr(m, 'descriptor_config', config)
    with pytest.raises(RuntimeError):
        m.main()
    assert m.STAGE == stage and m.ACTION == 'provision'


def test_restart_control_success_cleanup_diagnostic_sink_failure_does_not_change_event(tmp_path, monkeypatch):
    m = host(); external = DockerBoundary(m)
    monkeypatch.setattr(m, 'wait_for_boot', lambda *args, **kwargs: None)
    original = Path.write_text
    def write(path, *args, **kwargs):
        if path.name == 'control-credential-cleanup.json': raise OSError(SECRET)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'write_text', write)
    after, event = m.restart_control(external, tmp_path, external.binding['container_id'], external.binding, 'image')
    assert external.actions == ['inspect', 'arm', 'provision', 'event', 'inspect', 'revoke']
    assert external.restarts == 1 and after['host_pid'] == 222 and event['boot'] == external.new_boot
    assert (tmp_path / 'control-restart-binding.json').exists()
