"""Slice4 runner/credential source composition; Docker is doubled, never executed."""
from contextlib import contextmanager
import copy
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import tarfile
import time
from types import SimpleNamespace

import pytest
from flask import Flask, current_app

from playground_overlay_fixture import ROOT, load
from docassemble_executor import resumption_capture as producer
from test_playground_control_authority import authority
from test_playground_control_readback import resumed_control
from test_playground_control_resumption import helper, checkpoint, armed, boot, PREPARATION
from test_resumption_capture import fixed_code, orchestrate, admitted

RUNNER_PATH = ROOT / 'uv-experiment/run-playground-install-proof.py'
CREDENTIAL_PATH = PREPARATION / 'playground_control_credentials.py'
FIXED_RUNNER_PATH = PREPARATION / 'playground_control_runner.py'
NATIVE_SUBPROCESS_RUN = subprocess.run


def host():
    load('proof_resources', ROOT / 'uv-experiment/proof_resources.py')
    from playground_control_event_wip_fixture import event_runner
    return event_runner(load('slice4_host_runner', RUNNER_PATH))


def credentials():
    return load('slice4_credentials', CREDENTIAL_PATH)


def fixed_runner():
    return load('slice4_fixed_runner', FIXED_RUNNER_PATH)


def binding():
    return {'run_id': '1' * 32, 'container_id': '2' * 64, 'source_sha256': '3' * 64, 'zip_sha256': '4' * 64}


class DockerBoundary:
    """Only runner external Docker/tooling boundaries. No actual image proof."""
    def __init__(self, module, failure=None):
        self.module, self.failure = module, failure
        self.binding = binding()
        self.commands, self.actions, self.restarts = [], [], 0
        self.old_boot, self.new_boot = boot('100'), boot('200')
        self.image_id = 'sha256:' + '5' * 64
        self.rows = {'Id': self.binding['container_id'], 'Name': '/' + module.NAMES[4], 'Image': self.image_id,
            'HostConfig': {'RestartPolicy': {'Name': 'no', 'MaximumRetryCount': 0}}, 'RestartCount': 0,
            'State': {'Running': True, 'Pid': 111, 'StartedAt': 'first'}}
        self.sources = module.producer_source_manifest(ROOT / 'uv-experiment/preparation')
        if failure == 'policy': self.rows['HostConfig']['RestartPolicy']['Name'] = 'always'
        if failure == 'source': self.sources = {**self.sources, next(iter(self.sources)): '0' * 64}
        if failure == 'container': self.rows['Id'] = '0' * 64
    def __call__(self, argv, check=True, timeout=600, **kwargs):
        self.commands.append((list(argv), timeout, kwargs))
        output, code = '', 0
        if argv[:3] == ['docker', 'image', 'inspect']:
            output = json.dumps([{'Id': self.image_id}])
        elif argv[:2] == ['docker', 'inspect']:
            output = json.dumps([self.rows])
        elif argv[:2] == ['docker', 'restart']:
            self.restarts += 1
            if self.failure == 'restart': raise subprocess.TimeoutExpired(argv, timeout)
            self.rows['State'].update(Pid=222, StartedAt='second')
            if self.failure == 'image': self.rows['Image'] = 'sha256:' + '6' * 64
        elif '-i' in argv:
            data = json.loads(kwargs['input'])
            action = data['action']; self.actions.append(action)
            assert argv[-3:] == ['-I', '-B', str(producer.CODE / 'playground_control_runner.py')]
            assert data['binding'] == self.binding
            if action == 'inspect':
                value = {'boot': self.new_boot if self.restarts else self.old_boot, 'python': self.module.PYTHON, 'producer_sources': self.sources}
            elif action == 'arm':
                assert data['preboot'] == self.old_boot and data['image_id'] == self.image_id.removeprefix('sha256:')
                value = {'boot': self.old_boot, 'nonce': '7' * 64, 'authorization_sha256': '8' * 64}
            elif action == 'provision':
                value = {'provisioned': True}
            elif action == 'event':
                value = {'boot': self.new_boot, 'image_id': self.image_id.removeprefix('sha256:'), 'binding': self.binding,
                         'nonce': '7' * 64, 'authorization_sha256': '8' * 64, 'event_sha256': '9' * 64}
                if self.failure == 'nonce': value['nonce'] = '0' * 64
                if self.failure == 'boot': value['boot'] = self.old_boot
                if self.failure == 'seal': code = 1
            elif action == 'revoke':
                value = {'revoked': True, 'unlinked': True, 'credential_created': True}
            if self.failure == action: code = 1
            output = producer.canonical(value).decode()
        else:
            raise AssertionError('unexpected Docker boundary command')
        return subprocess.CompletedProcess(argv, code, output, '')


@pytest.mark.parametrize('failure', [None, 'policy', 'source', 'container', 'arm', 'provision', 'restart', 'image', 'nonce', 'boot', 'seal', 'revoke', 'ready'])
def test_runner_one_restart_identity_and_cleanup_order(tmp_path, monkeypatch, failure):
    module = host(); external = DockerBoundary(module, failure)
    order, preserved = [], []
    real = external.__call__
    def run(argv, **kwargs):
        if '-i' in argv: order.append(json.loads(kwargs['input'])['action'])
        if argv[:2] == ['docker', 'restart']: order.append('restart')
        return real(argv, **kwargs)
    def ready(*args, **kwargs):
        order.append('ready')
        assert kwargs['timeout'] <= 600
        if failure == 'ready': raise RuntimeError('ready refused')
    monkeypatch.setattr(module, 'wait_for_boot', ready)
    monkeypatch.setattr(module, 'preserve_failed_stage', lambda *args, **kwargs: preserved.append((order[:], kwargs['private_safe'])))
    if failure is None:
        after, event = module.restart_control(run, tmp_path, external.binding['container_id'], external.binding, 'image')
        assert order == ['inspect', 'arm', 'provision', 'restart', 'ready', 'event', 'inspect', 'revoke']
        assert after['host_pid'] == 222 and event['boot'] == external.new_boot and not preserved
        assert json.loads((tmp_path / 'control-credential-cleanup.json').read_text())['revocation_and_unlink_confirmed'] is True
    else:
        with pytest.raises((AssertionError, RuntimeError, subprocess.TimeoutExpired)):
            module.restart_control(run, tmp_path, external.binding['container_id'], external.binding, 'image')
        assert len(preserved) == 1
        if 'provision' in order:
            assert order[-1] == 'revoke' and preserved[0][0][-1] == 'revoke'
            assert preserved[0][1] is (failure != 'revoke')
        assert not (tmp_path / 'control-restart-binding.json').exists() or failure == 'revoke'
    assert external.restarts == (0 if failure in ('policy', 'source', 'container', 'arm', 'provision') else 1)
    for command, timeout, data in external.commands:
        assert timeout <= 600
        assert 'api_key' not in ' '.join(command)
        assert 'env' not in data


def test_runner_ready_does_not_substitute_for_pending_seal(tmp_path, monkeypatch):
    module = host(); external = DockerBoundary(module)
    waits = []
    def run(argv, **kwargs):
        result = external(argv, **kwargs)
        if '-i' in argv and json.loads(kwargs['input'])['action'] == 'event':
            waits.append('event')
            if waits.count('event') == 1: result.stdout = producer.canonical({'pending': True}).decode()
        return result
    monkeypatch.setattr(module, 'wait_for_boot', lambda *args, **kwargs: waits.append('ready'))
    monkeypatch.setattr(module.time, 'sleep', lambda *_: None)
    module.restart_control(run, tmp_path, external.binding['container_id'], external.binding, 'image')
    assert waits == ['ready', 'event', 'event'] and external.restarts == 1


def test_private_exports_exclude_escrow_and_failclosed_cleanup(tmp_path, monkeypatch):
    module = host()
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode='w') as output:
        for name, raw in [('run/event.json', b'{}'), ('run/terminal-credential.json', b'SECRET')]:
            entry = tarfile.TarInfo(name); entry.size = len(raw); output.addfile(entry, io.BytesIO(raw))
    commands = []
    def run(argv, **kwargs):
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, archive.getvalue() if kwargs.get('binary') else '', b'' if kwargs.get('binary') else '')
    with pytest.raises(AssertionError): module.copy_private_control(run, tmp_path, 'control', tmp_path / 'copy')
    assert '--exclude=terminal-credential.json' in commands[0]
    monkeypatch.setattr(module, 'capture_boot_diagnostics', lambda *args: None)
    commands.clear()
    module.preserve_failed_stage(run, tmp_path, 'control', 'failed', private_safe=False)
    assert commands == []
    assert set(row['outcome'] for row in json.loads((tmp_path / 'failed-failed-copy.json').read_text()).values()) == {'blocked-credential-cleanup'}


@pytest.mark.parametrize('kind', ['container', 'procs', 'wchan'])
def test_failure_diagnostics_redact_key_shaped_tokens(tmp_path, monkeypatch, kind):
    module = host(); key = 'Slice4EphemeralCredential1234567'
    assert len(key) == 32
    monkeypatch.setattr(module, 'read_boot_status', lambda *_: {})
    def run(argv, **kwargs): return subprocess.CompletedProcess(argv, 1, 'safe '+key, '\n'+key)
    module.capture_boot_diagnostics(run, tmp_path, 'control', 'failed', {})
    raw = (tmp_path / ('failed-' + kind + '.log')).read_text()
    assert key not in raw and '[redacted-key-shaped-token]' in raw


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_fixed_runner_authenticates_actual_producer_event(fixed_code, monkeypatch):
    worker = fixed_code
    sessions = orchestrate(worker, monkeypatch)
    assert sessions[0].sealed
    admitted(worker.control)
    runner = fixed_runner()
    monkeypatch.setattr(runner, 'current_boot', lambda: boot('200'))
    monkeypatch.setattr(worker.helper, 'BASE', worker.base)
    # Constructor default binds the original base; explicit external test boundary.
    chain = worker.helper.ControlResumptionChain
    monkeypatch.setattr(worker.helper, 'ControlResumptionChain', lambda value, **kwargs: chain(value, worker.base, **kwargs))
    result = runner.handle({'action': 'event', 'binding': worker.binding}, producer, worker.helper, worker.control.paths,
                           {'producer_sources': worker.authorization['producer_sources']})
    assert result['boot'] == boot('200') and result['nonce'] == worker.authorization['nonce']
    original = (worker.directory / 'resumption-event.json').read_bytes()
    value = json.loads(original); value['event']['resumption']['host_generation'] = 3
    (worker.directory / 'resumption-event.json').write_bytes(producer.canonical(value))
    with pytest.raises(AssertionError):
        runner.handle({'action': 'event', 'binding': worker.binding}, producer, worker.helper, worker.control.paths,
                      {'producer_sources': worker.authorization['producer_sources']})
    (worker.directory / 'resumption-event.json').write_bytes(original)


@pytest.fixture
def credential_api(authority, tmp_path, monkeypatch):
    if os.geteuid() != 0: pytest.skip('actual root-owned credential escrow/lock cases')
    module = credentials(); base = tmp_path / 'credential-private'; base.mkdir(mode=0o700)
    value = binding(); directory = base / value['run_id']; directory.mkdir(mode=0o700)
    monkeypatch.setattr(module, 'BASE', base)
    h = load('credential_private_handoff', PREPARATION / 'playground_control_handoff.py')
    now = time.monotonic_ns()
    credential = {'format': 1, 'binding': value, 'authorization_sha256': '6'*64, 'actor_id': '1', 'issued_ns': now, 'expires_ns': now+600_000_000_000}
    payload = {'action': 'provision', 'credential': credential, 'sources': {}, 'runtime_root': '/unused', 'runtime_material': {}}
    records, mutations, serialization = {}, [], []
    # Actual decorator, managed_installation and environment-first SQL lock body.
    # SQLite connection/storage replaces the external PostgreSQL/Redis services,
    # not the writer/serialization policy or environment existence predicate.
    import sys
    from sqlalchemy import event
    monkeypatch.setenv('DA_UV_MANAGED', 'true')
    sql_lock = load('slice4_real_sql_api_authority', ROOT / 'docassemble_webapp/docassemble/webapp/users/managed.py')
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.users.managed', sql_lock)
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.extensions', SimpleNamespace(db=SimpleNamespace(engine=authority.engine)))
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.database', SimpleNamespace(dbtableprefix='proof_'))
    decorators = load('slice4_real_serialized_api_writer', ROOT / 'docassemble_webapp/docassemble/webapp/utils/managed_api_keys.py')
    active = []
    def begin(connection): active.append(connection)
    def finished(connection): active.remove(connection)
    def query(connection, cursor, statement, *args):
        assert connection in active and statement.lstrip().startswith('SELECT'), 'credential changed product SQL'
        assert 'environment_state' in statement
        serialization.append('environment-locked')
    event.listen(authority.engine, 'begin', begin)
    event.listen(authority.engine, 'commit', finished)
    event.listen(authority.engine, 'rollback', finished)
    event.listen(authority.engine, 'before_cursor_execute', query)
    def keys(pattern):
        import fnmatch
        return [key.encode() for key in records if fnmatch.fnmatchcase(key, pattern)]
    def store(key, raw):
        assert len(active) == 1 and serialization[-1] == 'environment-locked'
        saved = h._decode((directory / 'terminal-credential.json').read_bytes())
        assert saved['api_key'] not in str(payload) and (directory / 'terminal-credential.json').stat().st_mode & 0o777 == 0o600
        assert saved['binding'] == value and saved['authorization_sha256'] == credential['authorization_sha256']
        records[key] = raw.encode(); mutations.append(('set', key))
    def delete(key):
        assert len(active) == 1 and serialization[-1] == 'environment-locked'
        mutations.append(('delete', key)); records.pop(key, None)
    from docassemble.base.generate_key import random_alphanumeric
    # Only pinned Redis transport/client construction is doubled; actual API,
    # context fingerprinting and SQL creator/serialization source execute.
    class Connection:
        def __init__(self, host, port, db, username=None, password=None):
            self.host, self.port, self.db = host, int(port), int(db)
            self.username, self.password = username, password
    class SSLConnection(Connection):
        def __init__(self, host, port, db, username=None, password=None, ssl_ca_certs=None, ssl_check_hostname=True):
            super().__init__(host, port, db, username, password)
    class UnixDomainSocketConnection(Connection):
        def __init__(self, path, db, username=None, password=None):
            self.path, self.db, self.username, self.password = path, int(db), username, password
    class ConnectionPool:
        connection_class = Connection
        def __init__(self):
            self.connection_kwargs = dict(host='redis.original', port='6379', db=0, username=None, password=None)
    class Redis:
        def __init__(self):
            self.connection_pool = ConnectionPool()
            self.keys, self.set, self.get, self.delete = keys, store, lambda key: records.get(key), delete
    redis_module = SimpleNamespace(Redis=Redis, ConnectionPool=ConnectionPool)
    monkeypatch.setitem(sys.modules, 'redis', redis_module)
    monkeypatch.setitem(sys.modules, 'redis.connection', SimpleNamespace(Connection=Connection, SSLConnection=SSLConnection, UnixDomainSocketConnection=UnixDomainSocketConnection))
    namespace = dict(json=json, re=__import__('re'), hashlib=hashlib, codecs=__import__('codecs'), current_app=current_app,
        r=Redis(), sql_engine=authority.engine, sql_prefix='proof_',
        sql_construction={'url': authority.engine.url.render_as_string(hide_password=False), 'connect_args': {}},
        random_alphanumeric=random_alphanumeric, serialized_api_key_writer=decorators.serialized_api_key_writer,
        this_thread=SimpleNamespace(), logmessage=lambda *_: None)
    api = module.api_functions((ROOT/module.API).read_bytes(), (ROOT/module.CRYPTO).read_bytes(), namespace)
    app = Flask('slice4-credential'); app.secret_key = 'actual-source-crypto-secret'
    try:
        with app.app_context():
            yield SimpleNamespace(module=module, h=h, payload=payload, directory=directory, api=api,
                                  records=records, mutations=mutations, serialization=serialization)
        assert not active
    finally:
        event.remove(authority.engine, 'begin', begin)
        event.remove(authority.engine, 'commit', finished)
        event.remove(authority.engine, 'rollback', finished)
        event.remove(authority.engine, 'before_cursor_execute', query)


@pytest.mark.parametrize('failure', [None, 'before-write', 'after-write', 'store-unavailable', 'delete-error', 'delete-noop', 'unlink-error'])
def test_real_api_escrow_revocation_success_failure_and_no_secret_output(credential_api, monkeypatch, failure):
    w=credential_api; api=w.api
    original_set=api['r'].set
    if failure in ('before-write','after-write'):
        def store(key, raw):
            if failure=='after-write': original_set(key,raw)
            raise OSError('private store failure')
        api['r'].set=store
    if failure in ('before-write','after-write'):
        with pytest.raises(OSError): w.module.operate(w.payload,w.h,api)
    else:
        result=w.module.operate(w.payload,w.h,api); assert result=={'provisioned':True}
    secret_raw=(w.directory/'terminal-credential.json').read_bytes(); secret=json.loads(secret_raw)['api_key']
    assert secret not in str(w.payload) and secret not in str(locals().get('result',{}))
    api['r'].set=original_set
    if failure=='store-unavailable': api['r'].get=lambda key: (_ for _ in ()).throw(OSError('store unavailable'))
    if failure=='delete-error': api['r'].delete=lambda key: (_ for _ in ()).throw(OSError('delete unavailable'))
    if failure=='delete-noop': api['r'].delete=lambda key: None
    if failure=='unlink-error':
        original_unlink = os.unlink
        def credential_unlink(path, *args, **kwargs):
            if str(path).startswith(('.terminal-credential', 'terminal-credential')):
                raise OSError('unlink unavailable')
            return original_unlink(path, *args, **kwargs)
        monkeypatch.setattr(w.module.os, 'unlink', credential_unlink)
    w.payload['action']='revoke'
    if failure in ('store-unavailable','delete-error','delete-noop','unlink-error'):
        with pytest.raises((OSError,AssertionError)): w.module.operate(w.payload,w.h,api)
        assert (w.directory/'terminal-credential.json').exists()
    else:
        result=w.module.operate(w.payload,w.h,api)
        assert result=={'revoked':True,'unlinked':True,'credential_created':True}
        assert not (w.directory/'terminal-credential.json').exists() and not w.records
        assert secret not in str(result)
    assert all(key.endswith(':info') for _,key in w.mutations)


def test_actual_collision_retry_refusal_never_deletes_unrelated_key(credential_api):
    w=credential_api; candidate='A'*32
    key='da:apikey:userid:1:key:'+w.api['encrypt_api_key'](candidate,current_app.secret_key)+':info'
    w.records[key]=json.dumps({'name':'unrelated','method':'none','permissions':[],'constraints':[],'last_four':candidate[-4:]}).encode()
    w.api['random_alphanumeric']=lambda length:candidate
    before=dict(w.records)
    with pytest.raises(AssertionError,match='candidate retry'): w.module.operate(w.payload,w.h,w.api)
    assert w.records==before and not w.mutations
    w.payload['action']='revoke'
    with pytest.raises(AssertionError,match='metadata changed'): w.module.operate(w.payload,w.h,w.api)
    assert w.records==before and not w.mutations


@pytest.mark.parametrize('field', ['actor_id','binding','authorization_sha256','name','permissions','constraints','method'])
def test_foreign_credential_or_stored_metadata_refused(credential_api, field):
    w=credential_api
    w.module.operate(w.payload,w.h,w.api)
    original=dict(w.records)
    if field in ('actor_id','binding','authorization_sha256'):
        if field=='binding': w.payload['credential'][field]={**binding(),'run_id':'0'*32}
        else:w.payload['credential'][field]='foreign'
    else:
        key=next(iter(w.records)); value=json.loads(w.records[key]);value[field]=['wrong'] if field in ('permissions','constraints') else 'wrong';w.records[key]=json.dumps(value).encode()
    w.payload['action']='revoke'
    with pytest.raises((AssertionError,FileNotFoundError,KeyError)):w.module.operate(w.payload,w.h,w.api)
    assert not any(action=='delete' for action,key in w.mutations)
    assert (w.directory/'terminal-credential.json').exists()


def test_cleanup_runtime_lock_and_closed_admission_remain_unchanged(tmp_path, monkeypatch):
    from docassemble_executor.admission import Admission
    from docassemble_executor.authority import RuntimeLock
    paths=SimpleNamespace(state_dir=tmp_path,runtime_venv=Path('/fixed/runtime'))
    Admission(tmp_path).close('proof closure')
    raw=(tmp_path/'admission.json').read_bytes()
    runner=fixed_runner();calls=[]
    import sys
    from docassemble_executor import authority as child_authority
    original_guarded=child_authority.guarded_popen
    # Canonical key order is required even for external native response fixtures.
    response=producer.canonical({'revoked':True,'unlinked':True,'credential_created':True}).decode()
    def popen(argv, lock_fd, extra_fds=(), **kwargs):
        with pytest.raises(BlockingIOError):
            with RuntimeLock(tmp_path):pass
        calls.append(argv)
        assert argv == [str(paths.runtime_venv / 'bin/python'), '-I', '-B', str(producer.CODE / 'playground_control_credentials.py')]
        return original_guarded([sys.executable, '-I', '-B', '-c', 'import sys;sys.stdin.buffer.read();sys.stdout.write('+repr(response)+')'], lock_fd, extra_fds=extra_fds, **kwargs)
    monkeypatch.setattr(child_authority,'guarded_popen',popen)
    payload={'action':'revoke','credential':{},'sources':{}}
    assert runner.credential_call(paths,producer,payload,provision=False)['revoked'] is True
    assert (tmp_path/'admission.json').read_bytes()==raw and len(calls)==1
    with pytest.raises(AssertionError,match='admission unavailable'):
        runner.credential_call(paths,producer,{**payload,'action':'provision'},provision=True)
    with RuntimeLock(tmp_path):
        with pytest.raises(BlockingIOError):runner.credential_call(paths,producer,payload,provision=False)
    assert len(calls)==1


@pytest.mark.parametrize('failure', ['timeout','oversize','partial','echo','nonzero'])
def test_native_credential_transport_failure_is_bounded_redacted_and_reaped(tmp_path, monkeypatch, failure):
    import sys
    from docassemble_executor.admission import Admission
    paths=SimpleNamespace(state_dir=tmp_path,runtime_venv=Path('/fixed/runtime'))
    Admission(tmp_path).close('closed during cleanup')
    admission=(tmp_path/'admission.json').read_bytes()
    runner=fixed_runner();monkeypatch.setattr(runner,'CREDENTIAL_SECONDS',.2)
    from docassemble_executor import authority as child_authority
    original_guarded=child_authority.guarded_popen; children=[]
    key='NativeCredentialTransport1234567'
    assert len(key)==32
    bodies={'timeout':'import time;time.sleep(30)',
            'oversize':'sys.stdout.write(key*70000);sys.stdout.flush()',
            'partial':'sys.stdout.write("{");sys.stdout.flush()',
            'echo':'sys.stdout.write(json.dumps({"api_key":key},sort_keys=True,separators=(",",":")));sys.stdout.flush()',
            'nonzero':'raise SystemExit(1)'}
    def popen(argv, lock_fd, extra_fds=(), **kwargs):
        assert key not in ' '.join(argv) and not any(key in value for value in os.environ.values())
        code='import sys,json; data=json.load(sys.stdin);key=data["credential"]["test_secret"];'+bodies[failure]
        assert key not in code and kwargs['stderr'] is subprocess.DEVNULL and kwargs['close_fds'] is True
        child=original_guarded([sys.executable,'-I','-B','-c',code],lock_fd,extra_fds=extra_fds,**kwargs);children.append(child);return child
    monkeypatch.setattr(child_authority,'guarded_popen',popen)
    start=time.monotonic()
    with pytest.raises((AssertionError,RuntimeError,ValueError)) as error:
        runner.credential_call(paths,producer,{'action':'revoke','credential':{'test_secret':key},'sources':{}},provision=False)
    assert time.monotonic()-start < 2 and key not in str(error.value)
    assert len(children)==1 and children[0].poll() is not None
    assert not Path('/proc/'+str(children[0].pid)).exists()
    assert (tmp_path/'admission.json').read_bytes()==admission


@pytest.mark.parametrize('authority',['api-boot-gates'],indirect=True)
@pytest.mark.parametrize('failure',[None,'boot','config'])
def test_fixed_runner_real_arm_checkpoint_preflight_consumes_failure(checkpoint,monkeypatch,failure):
    worker=checkpoint;runner=fixed_runner();control=worker.control
    monkeypatch.setattr(producer,'REPOSITORY',ROOT)
    cls=worker.helper.ControlResumptionArm
    monkeypatch.setattr(worker.helper,'ControlResumptionArm',lambda binding:cls(binding,worker.base))
    monkeypatch.setattr(runner,'current_boot',lambda:boot('200' if failure=='boot' else '100'))
    monkeypatch.setattr('sqlalchemy.create_engine',lambda *args,**kwargs:control.authority.engine)
    monkeypatch.setattr(control.authority.engine,'dispose',lambda:None)
    # External PostgreSQL construction only; real Preparation table/authority reads.
    def construct(service,engine,authorize,prefix):
        service.engine,service.authorize,service.prefix,service.tables=engine,authorize,prefix,control.authority.tables
    monkeypatch.setattr('docassemble.base.managed_preparation.Preparation.__init__',construct)
    if failure=='config':monkeypatch.setattr('docassemble_executor.config.load_config',lambda *_:(_ for _ in ()).throw(OSError('config unavailable')))
    manifest={'producer_sources':worker.helper.producer_source_manifest(PREPARATION)}
    payload={'action':'arm','binding':worker.binding,'preboot':boot(),'image_id':'d'*64}
    inputs=worker.helper.read_local_inputs(control.paths)
    audit=control.authority.helper.AUDIT.read_bytes()
    if failure is None:
        result=runner.handle(payload,producer,worker.helper,control.paths,manifest)
        assert result['authorization_sha256']==producer.sha((worker.directory/'authorization.json').read_bytes())
        assert result['boot']==boot() and (worker.base/'armed.json').exists()
    else:
        with pytest.raises((AssertionError,OSError)):runner.handle(payload,producer,worker.helper,control.paths,manifest)
        assert (worker.directory/'authorization.started').exists()
        assert not (worker.directory/'authorization.json').exists() and not (worker.base/'armed.json').exists()
    assert worker.helper.read_local_inputs(control.paths)==inputs and control.authority.helper.AUDIT.read_bytes()==audit
    with pytest.raises(FileExistsError):runner.handle(payload,producer,worker.helper,control.paths,manifest)


def test_real_api_revokes_only_intended_key_after_local_expiry(credential_api,monkeypatch):
    w=credential_api
    issued=time.monotonic_ns()-700_000_000_000
    w.payload['credential'].update(issued_ns=issued,expires_ns=issued+600_000_000_000)
    real_time=w.module.time.monotonic_ns
    monkeypatch.setattr(w.module.time,'monotonic_ns',lambda:issued+1)
    assert w.module.operate(w.payload,w.h,w.api)=={'provisioned':True}
    monkeypatch.setattr(w.module.time,'monotonic_ns',real_time)
    foreign='Z'*32
    address='da:apikey:userid:1:key:'+w.api['encrypt_api_key'](foreign,current_app.secret_key)+':info'
    info=json.dumps({'name':'unrelated','method':'none','constraints':[],'permissions':[],'last_four':foreign[-4:]}).encode()
    w.records[address]=info
    w.payload['action']='revoke'
    assert w.module.operate(w.payload,w.h,w.api)['revoked'] is True
    assert w.records=={address:info} and not (w.directory/'terminal-credential.json').exists()


def test_real_api_database_serialization_failure_precedes_escrow_and_write(credential_api,monkeypatch):
    w=credential_api
    import sys
    engine=sys.modules['docassemble.webapp.extensions'].db.engine
    monkeypatch.setattr(engine,'begin',lambda:(_ for _ in ()).throw(OSError('SQL unavailable')))
    with pytest.raises(OSError):w.module.operate(w.payload,w.h,w.api)
    assert not w.records and not w.mutations and not (w.directory/'terminal-credential.json').exists()


@pytest.mark.parametrize('mutation',['extra','missing','pid-bool','namespace-bool','tick-bool','duplicate','truncated','oversize','bad-source-digest'])
def test_host_rejects_malformed_or_aliasing_helper_envelope(mutation):
    module=host()
    value={'boot':boot(),'python':module.PYTHON,'producer_sources':module.producer_source_manifest(PREPARATION)}
    if mutation=='extra':value['api_key']='MustNotBeEvidenceCredential12345'
    if mutation=='missing':del value['boot']['executable']
    if mutation=='pid-bool':value['boot']['pid']=True
    if mutation=='namespace-bool':value['boot']['pid_namespace']['device']=False
    if mutation=='tick-bool':value['boot']['pid1_start_tick']=True
    if mutation=='bad-source-digest':value['producer_sources'][next(iter(value['producer_sources']))]='not-a-digest'
    raw=producer.canonical(value).decode()
    if mutation=='duplicate':raw=raw[:-1]+',"python":"duplicate"}'
    if mutation=='truncated':raw=raw[:10]
    if mutation=='oversize':raw='x'*(2*1024*1024+1)
    def run(argv,**kwargs):return subprocess.CompletedProcess(argv,0,raw,'')
    with pytest.raises((AssertionError,ValueError)) as error:
        module.fixed_operation(run,binding()['container_id'],binding(),'inspect')
    assert 'MustNotBeEvidenceCredential12345' not in str(error.value)


@pytest.mark.parametrize('archive_failure',['text','truncated','credential-member'])
def test_malformed_private_archive_refusal_keeps_witness_diagnostics_independent(tmp_path,monkeypatch,archive_failure):
    module=host();commands=[];diagnostics=[]
    raw=b'invalid archive'
    if archive_failure=='text':raw='not binary'
    if archive_failure=='credential-member':
        stream=io.BytesIO()
        with tarfile.open(fileobj=stream,mode='w') as archive:
            member=tarfile.TarInfo('run/.terminal-credential-escrow');member.size=3;archive.addfile(member,io.BytesIO(b'key'))
        raw=stream.getvalue()
    def run(argv,**kwargs):
        commands.append(argv)
        return subprocess.CompletedProcess(argv,0,raw if 'tar' in argv else '',b'' if 'tar' in argv else '')
    monkeypatch.setattr(module,'capture_boot_diagnostics',lambda *args:diagnostics.append('safe-diagnostics'))
    module.preserve_failed_stage(run,tmp_path,'control','failure')
    status=json.loads((tmp_path/'failure-failed-copy.json').read_text())
    assert status['root-witness']=={'outcome':'returned','exit':0}
    assert status['control-private']=={'outcome':'unavailable','exit':None}
    assert diagnostics==['safe-diagnostics']
    assert not (tmp_path/'failure-failed-control-private').exists()
    assert commands[0][:2]==['docker','cp'] and 'tar' in commands[1]


@pytest.mark.parametrize('changed', ['secret', 'redis-host', 'redis-db', 'sql-database', 'sql-prefix'])
def test_credential_context_change_refuses_cleanup_retains_original_live_record(credential_api, changed):
    w = credential_api
    assert w.module.operate(w.payload, w.h, w.api) == {'provisioned': True}
    raw = (w.directory / 'terminal-credential.json').read_bytes()
    context_raw = (w.directory / 'terminal-credential-context.json').read_bytes()
    before = dict(w.records)
    original_secret = current_app.secret_key
    original_pool = dict(w.api['r'].connection_pool.connection_kwargs)
    old_sql = (w.api['sql_engine'], w.api['sql_prefix'], w.api['sql_construction'])
    if changed == 'secret': current_app.secret_key = 'different-source-config-secret'
    elif changed == 'redis-host': w.api['r'].connection_pool.connection_kwargs['host'] = 'different.redis'
    elif changed == 'redis-db': w.api['r'].connection_pool.connection_kwargs['db'] = 9
    elif changed == 'sql-prefix': w.api['sql_prefix'] = 'other_'
    else:
        from sqlalchemy import create_engine
        engine = create_engine('sqlite:///different-source-target.db')
        w.api.update(sql_engine=engine, sql_construction={'url': str(engine.url), 'connect_args': {}})
    # Changed Redis selects an empty namespace; it must not be called at all.
    original_get = w.api['r'].get
    w.api['r'].get = lambda *_: pytest.fail('context mismatch reached Redis lookup')
    w.payload['action'] = 'revoke'
    with pytest.raises(AssertionError, match='authority context changed'):
        w.module.operate(w.payload, w.h, w.api)
    assert w.records == before and not any(action == 'delete' for action, _ in w.mutations)
    assert (w.directory / 'terminal-credential.json').read_bytes() == raw
    assert (w.directory / 'terminal-credential-context.json').read_bytes() == context_raw
    w.api['r'].get = original_get
    current_app.secret_key = original_secret
    w.api['r'].connection_pool.connection_kwargs = original_pool
    w.api.update(sql_engine=old_sql[0], sql_prefix=old_sql[1], sql_construction=old_sql[2])
    assert w.api['api_key_exists'](1, json.loads(raw)['api_key']) is True
    assert w.module.operate(w.payload, w.h, w.api)['revoked'] is True


@pytest.mark.parametrize('boundary', ['context-fsync', 'escrow-publish', 'context-revoke-publish', 'credential-unlink', 'after-unlink'])
def test_credential_context_partial_publication_and_unlink_recovery_failclosed(credential_api, monkeypatch, boundary):
    w = credential_api
    original_publish = w.module.publish_context
    original_unlink = w.module.os.unlink
    if boundary == 'context-fsync':
        original_fsync = w.module.os.fsync
        def fsync(fd):
            original_fsync(fd)
            raise OSError('context durability fault')
        with monkeypatch.context() as fault:
            fault.setattr(w.module.os, 'fsync', fsync)
            with pytest.raises(OSError): w.module.operate(w.payload, w.h, w.api)
        assert not w.records and not w.mutations
        assert not (w.directory / 'terminal-credential.json').exists()
        return
    if boundary == 'escrow-publish':
        original_link = w.module.os.link
        def link(source, destination, **kwargs):
            if destination == 'terminal-credential.json': raise OSError('escrow publication fault')
            return original_link(source, destination, **kwargs)
        with monkeypatch.context() as fault:
            fault.setattr(w.module.os, 'link', link)
            with pytest.raises(OSError): w.module.operate(w.payload, w.h, w.api)
        assert not w.records and not w.mutations
    else:
        w.module.operate(w.payload, w.h, w.api)
    w.payload['action'] = 'revoke'
    if boundary == 'escrow-publish':
        assert w.module.operate(w.payload, w.h, w.api)['revoked'] is True
        assert not (w.directory / '.terminal-credential-escrow').exists()
        return
    def publish(directory, h, value, **kwargs):
        if value['revoked']: raise OSError('verified revoke publication fault')
        return original_publish(directory, h, value, **kwargs)
    def unlink(name, **kwargs):
        if name == 'terminal-credential.json':
            if boundary == 'after-unlink': original_unlink(name, **kwargs)
            raise OSError('credential unlink fault')
        return original_unlink(name, **kwargs)
    with monkeypatch.context() as fault:
        if boundary == 'context-revoke-publish': fault.setattr(w.module, 'publish_context', publish)
        else: fault.setattr(w.module.os, 'unlink', unlink)
        with pytest.raises(OSError): w.module.operate(w.payload, w.h, w.api)
    assert not w.records, 'real API deletion must precede credential unlink'
    saved = json.loads((w.directory / 'terminal-credential-context.json').read_bytes())
    assert saved['revoked'] is (boundary != 'context-revoke-publish')
    assert w.module.operate(w.payload, w.h, w.api) == {'revoked': True, 'unlinked': True, 'credential_created': True}
    assert not (w.directory / 'terminal-credential.json').exists()


def test_missing_credential_context_with_live_escrow_never_confirms_absence(credential_api):
    w = credential_api
    w.module.operate(w.payload, w.h, w.api)
    (w.directory / 'terminal-credential-context.json').unlink()
    before = dict(w.records)
    w.payload['action'] = 'revoke'
    with pytest.raises(FileNotFoundError): w.module.operate(w.payload, w.h, w.api)
    assert w.records == before and (w.directory / 'terminal-credential.json').exists()


def test_credential_context_refuses_noncanonical_sensitive_inputs_and_sql_overrides(credential_api):
    w = credential_api
    for value in (float('nan'), object(), {1: 'bad-key'}, lambda: None):
        with pytest.raises(AssertionError): w.module.identity_value(value)
    pool = w.api['r'].connection_pool
    pool.connection_kwargs['db'] = True
    with pytest.raises(AssertionError): w.module.authentication_context(w.payload['credential'], w.api)
    pool.connection_kwargs['db'] = 0
    pool.connection_kwargs['credential_provider'] = object()
    with pytest.raises(AssertionError): w.module.authentication_context(w.payload['credential'], w.api)
    pool.connection_kwargs.pop('credential_provider')
    engine = w.api['sql_engine']
    creator = engine.pool._creator
    try:
        engine.pool._creator = lambda: None
        with pytest.raises(AssertionError, match='SQL authority creator'):
            w.module.authentication_context(w.payload['credential'], w.api)
    finally:
        engine.pool._creator = creator
    from sqlalchemy import event
    callback = lambda *args: None
    event.listen(engine.dialect, 'do_connect', callback)
    try:
        with pytest.raises(AssertionError, match='SQL authority connection hook'):
            w.module.authentication_context(w.payload['credential'], w.api)
    finally: event.remove(engine.dialect, 'do_connect', callback)


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_actual_event_pending_during_postadmission_producer_lock_then_accepts_seal(fixed_code, monkeypatch):
    import test_resumption_capture as capture_source
    worker = fixed_code
    runner = fixed_runner()
    chain = worker.helper.ControlResumptionChain
    monkeypatch.setattr(worker.helper, 'ControlResumptionChain', lambda value, **kwargs: chain(value, worker.base, **kwargs))
    monkeypatch.setattr(runner, 'current_boot', lambda: boot('200'))
    manifest = {'producer_sources': worker.authorization['producer_sources']}
    payload = {'action': 'event', 'binding': worker.binding}
    original_collector = capture_source.real_collector
    observations = []
    def collector(w, patch):
        actual = original_collector(w, patch)
        def paused(data, deadline):
            admitted(worker.control)
            assert not (worker.directory / 'resumption-event.json').exists()
            start = time.monotonic()
            observations.append(runner.handle(payload, producer, worker.helper, worker.control.paths, manifest))
            assert time.monotonic() - start < .7
            return actual(data, deadline)
        return paused
    monkeypatch.setattr(capture_source, 'real_collector', collector)
    assert orchestrate(worker, monkeypatch)[0].sealed
    assert observations == [{'pending': True}]
    assert runner.handle(payload, producer, worker.helper, worker.control.paths, manifest)['boot'] == boot('200')
    (worker.directory / 'resumption-event.json').write_bytes(b'{malformed')
    with pytest.raises((AssertionError, ValueError)):
        runner.handle(payload, producer, worker.helper, worker.control.paths, manifest)


@pytest.mark.parametrize('cleanup', ['same-context', 'context-mismatch'])
def test_actual_lost_provision_response_outer_cleanup_precedes_all_private_exports(credential_api, tmp_path, monkeypatch, cleanup):
    w = credential_api
    module = host()
    external = DockerBoundary(module)
    events = []
    def run(argv, **kwargs):
        if '-i' in argv:
            action = json.loads(kwargs['input'])['action']
            if action == 'provision':
                assert w.module.operate(w.payload, w.h, w.api) == {'provisioned': True}
                assert w.records and (w.directory / 'terminal-credential.json').exists()
                events.append('committed-response-lost')
                raise RuntimeError('lost helper response')
            if action == 'revoke':
                w.payload['action'] = 'revoke'
                if cleanup == 'context-mismatch':
                    current_app.secret_key = 'mismatched-configured-secret'
                    with pytest.raises(AssertionError, match='authority context changed'):
                        w.module.operate(w.payload, w.h, w.api)
                    assert w.records and (w.directory / 'terminal-credential.json').exists()
                    events.append('context-mismatch-retained')
                    raise RuntimeError('credential context mismatch')
                result = w.module.operate(w.payload, w.h, w.api)
                assert result['revoked'] is True and not w.records and not (w.directory / 'terminal-credential.json').exists()
                events.append('absence-unlink-confirmed')
                return subprocess.CompletedProcess(argv, 0, producer.canonical(result).decode(), '')
        if argv[:2] == ['docker', 'cp'] or 'tar' in argv:
            assert events[-1] in ('absence-unlink-confirmed', 'private-export')
            events.append('private-export')
            if 'tar' in argv:
                archive = io.BytesIO()
                with tarfile.open(fileobj=archive, mode='w'): pass
                return subprocess.CompletedProcess(argv, 0, archive.getvalue(), b'')
            return subprocess.CompletedProcess(argv, 0, '', '')
        return external(argv, **kwargs)
    monkeypatch.setattr(module, 'capture_boot_diagnostics', lambda *args: None)
    with pytest.raises(RuntimeError, match='lost helper response' if cleanup == 'same-context' else 'private exports blocked'):
        module.restart_control(run, tmp_path, external.binding['container_id'], external.binding, 'image')
    assert events == (['committed-response-lost', 'absence-unlink-confirmed', 'private-export', 'private-export', 'private-export']
                      if cleanup == 'same-context' else ['committed-response-lost', 'context-mismatch-retained'])
    assert external.restarts == 0
    assert json.loads((tmp_path / 'control-credential-cleanup.json').read_bytes())['revocation_and_unlink_confirmed'] is (cleanup == 'same-context')


def worker_retained_copy(original, destination, account):
    """Actual nonroot worker creates retained tree, not root chown/repair."""
    import shutil
    for parent in [original, *original.parents, destination.parent, *destination.parent.parents]:
        if str(parent).startswith('/tmp/'):
            parent.chmod(0o755)
    destination.parent.chmod(0o777)
    import sys
    child = NATIVE_SUBPROCESS_RUN([sys.executable, '-B', '-c',
        'import sys,shutil;from pathlib import Path;'
        'from docassemble_executor.legacy_adoption import drop_to_preparation_worker;'
        'drop_to_preparation_worker();'
        'source,destination=map(Path,sys.argv[1:]);'
        'shutil.copytree(source,destination);destination.chmod(0o700);'
        '[(path.chmod(0o700 if path.is_dir() else 0o600)) for path in destination.rglob("*")]',
        str(original), str(destination)], capture_output=True, timeout=10)
    assert child.returncode == 0, 'nonroot preparation copy refused'
    assert destination.stat().st_uid == account.pw_uid


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_provision_handle_and_prior_live_reader_real_worker_owned_retained_composition(armed, tmp_path, monkeypatch):
    # Fresh exec must work without an inherited source path, even in focused runs.
    monkeypatch.delenv('PYTHONPATH', raising=False)
    import pwd
    from docassemble_executor import authority as child_authority, inventory
    from docassemble_executor.admission import Admission
    from playground_control_retained import retained_read
    from playground_control_live import verify_live_material
    worker = armed
    account = pwd.getpwnam('nobody')
    monkeypatch.setenv('DA_ENVIRONMENT_USER', account.pw_name)
    original = worker.control.proof['authority']
    digest = original['published_bundle']['digest']
    old = Path(os.environ['DA_DURABLE_WORK_STORE']) / digest
    store = tmp_path / 'worker-store'; store.mkdir()
    retained = store / digest
    worker_retained_copy(old, retained, account)
    monkeypatch.setenv('DA_DURABLE_WORK_STORE', str(store))
    assert retained_read(retained, digest, 'installed-material.json') == b'{}'
    verify_live_material(worker.control.paths, original)
    chain = worker.helper.ControlResumptionChain
    monkeypatch.setattr(worker.helper, 'ControlResumptionChain', lambda value, **kwargs: chain(value, worker.base, **kwargs))
    monkeypatch.setattr(producer, 'REPOSITORY', ROOT)
    Admission(worker.control.paths.state_dir).open(consumers=True)
    # Actual helper operation in a native guarded exec; only Redis and SQL
    # service/client construction and synthetic runtime exec path are doubled.
    runner = fixed_runner()
    real_guarded = child_authority.guarded_popen
    import sqlite3
    database = tmp_path / 'credential-sqlite.db'
    connection = worker.control.authority.engine.raw_connection()
    target = sqlite3.connect(database)
    connection.driver_connection.backup(target); target.close(); connection.close()
    script = tmp_path / 'native_credential_operation.py'
    script.write_text(NATIVE_CREDENTIAL_OPERATION)
    def guarded(command, lock_fd, extra_fds=(), **kwargs):
        competing_mutator_refused()
        assert command[-1].endswith('playground_control_credentials.py')
        assert {os.readlink('/proc/self/fd/' + str(fd)) for fd in extra_fds} == {str(worker.control.paths.state_dir / 'traffic.lock'), str(worker.directory / 'lock')}
        import sys
        return real_guarded([sys.executable, '-B', str(script), str(PREPARATION), str(worker.base), str(database)], lock_fd, extra_fds=extra_fds, **kwargs)
    monkeypatch.setattr(child_authority, 'guarded_popen', guarded)
    original_verify = inventory.verify_environment
    verifications = []
    def competing_mutator_refused():
        import sys
        command = 'import sys;from pathlib import Path;from docassemble_executor.authority import RuntimeLock\ntry:\n with RuntimeLock(Path(sys.argv[1])): pass\nexcept BlockingIOError: raise SystemExit(17)\nraise SystemExit(0)'
        result = NATIVE_SUBPROCESS_RUN([sys.executable, '-B', '-c', command, str(worker.control.paths.state_dir)], capture_output=True, timeout=5)
        assert result.returncode == 17, 'verification-to-launch runtime mutation was admitted'
    def verify(*args):
        competing_mutator_refused()
        with pytest.raises(BlockingIOError), child_authority.RuntimeLock(worker.control.paths.state_dir): pass
        verifications.append('locked-verification')
        return original_verify(*args)
    monkeypatch.setattr(inventory, 'verify_environment', verify)
    before = worker.helper.read_local_inputs(worker.control.paths)
    manifest = {'producer_sources': worker.authorization['producer_sources']}
    assert runner.handle({'action': 'provision', 'binding': worker.binding}, producer, worker.helper, worker.control.paths, manifest) == {'provisioned': True}
    assert verifications == ['locked-verification'] and (worker.directory / 'terminal-credential.json').exists()
    assert worker.helper.read_local_inputs(worker.control.paths) == before
    raw = (retained / 'installed-material.json').read_bytes()
    (retained / 'installed-material.json').write_bytes(b'{"foreign":1}')
    with pytest.raises(AssertionError, match='retained material mismatch'):
        retained_read(retained, digest, 'installed-material.json')
    (retained / 'installed-material.json').write_bytes(raw)
    # Explicit owner mismatch remains refused; root-private reader is unchanged.
    from playground_control_handoff import private_read
    with pytest.raises(AssertionError, match='proof mode/owner'):
        private_read(retained / 'installed-material.json')


NATIVE_CREDENTIAL_OPERATION = '''import codecs,hashlib,json,re,runpy,sys,types,os
from pathlib import Path
from sqlalchemy import create_engine
from flask import Flask,current_app
prep,base,database=map(Path,sys.argv[1:])
for fd in Path('/proc/self/fd').iterdir():
    try: target=os.readlink(fd)
    except FileNotFoundError: continue
    assert not target.endswith(('/runtime.lock','/traffic.lock','/lock')), 'authority descriptor leaked to helper'
assert 'PYTHONPATH' not in os.environ, 'synthetic helper inherited PYTHONPATH'
# Pytest's firstparty source paths do not cross the fresh exec boundary.
sys.path.insert(0,str(prep.parents[1]/'docassemble_base'))
sys.path.insert(0,str(prep))
import playground_control_credentials as c
import playground_control_handoff as h
c.BASE=base
payload=json.load(sys.stdin)
engine=create_engine('sqlite:///'+str(database))
from docassemble.base.managed_preparation import PreparationError
sys.modules['docassemble.webapp.extensions']=types.SimpleNamespace(db=types.SimpleNamespace(engine=engine))
sys.modules['docassemble.webapp.database']=types.SimpleNamespace(dbtableprefix='proof_')
sql=types.ModuleType('docassemble.webapp.users.managed')
exec(compile((prep.parents[1]/'docassemble_webapp/docassemble/webapp/users/managed.py').read_bytes(),'native_sql_lock','exec'),sql.__dict__)
sys.modules[sql.__name__]=sql
writer=runpy.run_path(str(prep.parents[1]/'docassemble_webapp/docassemble/webapp/utils/managed_api_keys.py'))
class Connection:
    def __init__(self,host,port,db,username=None,password=None):
        self.host,self.port,self.db=host,int(port),int(db)
        self.username,self.password=username,password
class SSLConnection(Connection):pass
class UnixDomainSocketConnection(Connection):pass
class ConnectionPool:
    connection_class=Connection
    def __init__(self):self.connection_kwargs=dict(host='redis.service.double',port='6379',db=0,username=None,password=None)
class Redis:
    def __init__(self):self.connection_pool=ConnectionPool();self.records={}
    def keys(self,pattern):
        import fnmatch
        return [key.encode() for key in self.records if fnmatch.fnmatchcase(key,pattern)]
    def get(self,key):return self.records.get(key)
    def set(self,key,raw):self.records[key]=raw.encode()
    def delete(self,key):self.records.pop(key,None)
sys.modules['redis']=types.SimpleNamespace(Redis=Redis,ConnectionPool=ConnectionPool)
sys.modules['redis.connection']=types.SimpleNamespace(Connection=Connection,SSLConnection=SSLConnection,UnixDomainSocketConnection=UnixDomainSocketConnection)
from docassemble.base.generate_key import random_alphanumeric
api=c.api_functions((prep.parents[1]/c.API).read_bytes(),(prep.parents[1]/c.CRYPTO).read_bytes(),dict(json=json,re=re,hashlib=hashlib,codecs=codecs,current_app=current_app,r=Redis(),serialized_api_key_writer=writer['serialized_api_key_writer'],random_alphanumeric=random_alphanumeric,this_thread=types.SimpleNamespace(),logmessage=lambda *_:None,sql_engine=engine,sql_prefix='proof_',sql_construction={'url':str(engine.url),'connect_args':{}}))
app=Flask('native-credential-operation');app.secret_key='source-fixture-secret'
with app.app_context(): result=c.operate(payload,h,api)
assert len(api['r'].records)==1
sys.stdout.buffer.write(c.canonical(result));sys.stdout.buffer.flush()
'''


@pytest.mark.parametrize('member_name', ['terminal-credential-context.json', '.terminal-credential-context'])
def test_sensitive_context_fingerprints_and_temporaries_never_export(tmp_path, member_name):
    module = host()
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as archive:
        entry = tarfile.TarInfo('run/' + member_name); entry.size = 2
        archive.addfile(entry, io.BytesIO(b'{}'))
    commands = []
    def run(argv, **kwargs):
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, stream.getvalue(), b'')
    with pytest.raises(AssertionError): module.copy_private_control(run, tmp_path, 'control', tmp_path / 'private-copy')
    assert '--exclude=terminal-credential-context.json' in commands[0] and '--exclude=.terminal-credential-context' in commands[0]
    assert not (tmp_path / 'private-copy').exists()


def test_redis_context_uses_effective_unix_and_tls_transport_without_connection(credential_api, tmp_path):
    w = credential_api
    import sys
    transport = sys.modules['redis.connection']
    pool = w.api['r'].connection_pool
    pool.connection_class = transport.UnixDomainSocketConnection
    pool.connection_kwargs = dict(path=str(tmp_path / 'redis.sock'), db=4, username=None, password=None)
    value = w.module.redis_identity(w.api['r'])
    assert value['path'] == str(tmp_path / 'redis.sock') and value['db'] == 4 and 'host' not in value
    pool.connection_class = transport.SSLConnection
    certificate = tmp_path / 'redis-ca.crt'; certificate.write_bytes(b'fixture-certificate-one')
    pool.connection_kwargs = dict(host='Redis.Example', port='6380', db=2, username=None, password=None, ssl_ca_certs=str(certificate))
    first = w.module.redis_identity(w.api['r'])
    assert first['host'] == 'redis.example' and first['port'] == 6380 and first['tls']['ssl_check_hostname'] is True
    certificate.write_bytes(b'fixture-certificate-two')
    second = w.module.redis_identity(w.api['r'])
    assert w.module.fingerprint('redis', first) != w.module.fingerprint('redis', second)
    pool.connection_kwargs['custom_callback'] = lambda: None
    with pytest.raises(AssertionError, match='Redis authority callback'): w.module.redis_identity(w.api['r'])


@pytest.mark.parametrize('private_record', ['authorization.json', 'authorization.started', 'armed.json'])
@pytest.mark.parametrize('corruption', ['missing', 'malformed'])
@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_actual_event_absent_seal_never_retries_malformed_or_missing_private_authorization(armed, monkeypatch, private_record, corruption):
    worker = armed
    runner = fixed_runner()
    monkeypatch.setattr(producer, 'REPOSITORY', ROOT)
    chain = worker.helper.ControlResumptionChain
    monkeypatch.setattr(worker.helper, 'ControlResumptionChain', lambda value, **kwargs: chain(value, worker.base, **kwargs))
    payload = {'action': 'event', 'binding': worker.binding}
    manifest = {'producer_sources': worker.authorization['producer_sources']}
    assert runner.handle(payload, producer, worker.helper, worker.control.paths, manifest) == {'pending': True}
    path = (worker.base if private_record == 'armed.json' else worker.directory) / private_record
    if corruption == 'missing': path.unlink()
    else: path.write_bytes(b'{malformed')
    with pytest.raises((AssertionError, ValueError, FileNotFoundError)):
        runner.handle(payload, producer, worker.helper, worker.control.paths, manifest)
