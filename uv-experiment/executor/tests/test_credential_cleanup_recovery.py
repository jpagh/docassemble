"""R1/R2: actual configured credential helper, guardian and fixed outer cleanup."""
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from types import SimpleNamespace

import pytest

from playground_overlay_fixture import ROOT
from docassemble_executor import resumption_capture as producer
from test_playground_control_authority import authority
from test_playground_control_readback import resumed_control
from test_playground_control_resumption import helper, checkpoint, armed, PREPARATION
from test_playground_control_runner import (
    DockerBoundary, fixed_runner, host, worker_retained_copy,
)


# Fixed declarative helper/writer closure, copied as exact source (not imported by
# the fixture). The child must discover these through runtime_source_loaders.
RUNTIME_FIRSTPARTY_SOURCES = {
    'docassemble.base': 'docassemble_base/docassemble/base/__init__.py',
    'docassemble.base.generate_key': 'docassemble_base/docassemble/base/generate_key.py',
    'docassemble.base.managed': 'docassemble_base/docassemble/base/managed.py',
    'docassemble.base.managed_preparation': 'docassemble_base/docassemble/base/managed_preparation.py',
    'docassemble.base.managed_records': 'docassemble_base/docassemble/base/managed_records.py',
    'docassemble.webapp': 'docassemble_webapp/docassemble/webapp/__init__.py',
    'docassemble.webapp.users': 'docassemble_webapp/docassemble/webapp/users/__init__.py',
    'docassemble.webapp.users.blueprint': 'docassemble_webapp/docassemble/webapp/users/blueprint.py',
    'docassemble.webapp.users.managed': 'docassemble_webapp/docassemble/webapp/users/managed.py',
    'docassemble.webapp.utils.managed_api_keys': 'docassemble_webapp/docassemble/webapp/utils/managed_api_keys.py',
}


NATIVE_CONFIGURED_CLEANUP = r'''import codecs,hashlib,json,os,re,sys,types,importlib.machinery
from pathlib import Path
def source_code(loader,fullname):
    path=loader.get_filename(fullname)
    return compile(Path(path).read_bytes(),path,'exec',dont_inherit=True)
importlib.machinery.SourceFileLoader.get_code=source_code
from sqlalchemy import create_engine,event
prep,base,database,store,trace,fault,code,runtime,material,observations=map(Path,sys.argv[1:])
for entry in Path('/proc/self/fd').iterdir():
    try: target=os.readlink(entry)
    except FileNotFoundError: continue
    assert not target.endswith(('/runtime.lock','/traffic.lock','/lock')), 'authority FD leaked'
sys.path.insert(0,str(runtime))
sys.path.insert(0,str(prep))
import playground_control_credentials as c
import playground_control_handoff as h
c.BASE=base;c.CODE=code
payload=json.load(sys.stdin)
engine=create_engine('sqlite:///'+str(database))
assert not any(name.startswith('docassemble.') for name in sys.modules), 'fixture preimported firstparty'
origins=c.runtime_source_loaders(str(Path(sys.prefix).resolve()),json.loads(material.read_bytes()))
sys.modules['docassemble.webapp.extensions']=types.SimpleNamespace(db=types.SimpleNamespace(engine=engine,init_app=lambda app:None))
sys.modules['docassemble.webapp.database']=types.SimpleNamespace(dbtableprefix='proof_',alchemy_connect_string=str(engine.url),alchemy_connect_args={})
sys.modules['docassemble.webapp.config']=types.SimpleNamespace(daconfig={'secretkey':'source-fixture-secret'})
sys.modules['docassemble.webapp.utils.logger']=types.SimpleNamespace(logmessage=lambda *_:None)
sys.modules['docassemble.base.thread_context']=types.SimpleNamespace(this_thread=types.SimpleNamespace())
class Connection:
    def __init__(self,host,port,db,username=None,password=None):
        self.host,self.port,self.db=host,int(port),int(db)
        self.username,self.password=username,password
class SSLConnection(Connection):pass
class UnixDomainSocketConnection(Connection):pass
class ConnectionPool:
    connection_class=Connection
    def __init__(self):self.connection_kwargs=dict(host='redis.service.double',port='6379',db=0,username=None,password=None)
def record(event):
    with trace.open('a') as output: output.write(event+'\n')
def exception(kind,value,tb):
    import traceback
    record('error:'+kind.__name__+':'+','.join(frame.name+'@'+str(frame.lineno) for frame in traceback.extract_tb(tb)))
sys.excepthook=exception
@event.listens_for(engine,'before_cursor_execute')
def authority_select(connection,cursor,statement,*args):
    assert statement.lstrip().upper().startswith('SELECT'), 'helper mutated SQL'
    record('writer-lock')
from docassemble.base import generate_key
original_random=generate_key.random_alphanumeric
def random_alphanumeric(length):
    record('generate');return original_random(length)
generate_key.random_alphanumeric=random_alphanumeric
class Redis:
    def __init__(self):self.connection_pool=ConnectionPool()
    def records(self):return json.loads(store.read_text())
    def keys(self,pattern):
        import fnmatch
        return [key.encode() for key in self.records() if fnmatch.fnmatchcase(key,pattern)]
    def get(self,key):
        value=self.records().get(key);record('lookup-present' if value is not None else 'lookup-absent')
        return value.encode() if value is not None else None
    def set(self,key,raw):
        assert (base/payload['credential']['binding']['run_id']/'terminal-credential.json').is_file()
        values=self.records();values[key]=raw;store.write_text(json.dumps(values));record('set')
    def delete(self,key):
        if point=='revoke-delete-noop': record('delete-noop');return
        values=self.records();values.pop(key,None);store.write_text(json.dumps(values));record('delete')
sys.modules['redis']=types.SimpleNamespace(Redis=Redis,ConnectionPool=ConnectionPool)
sys.modules['redis.connection']=types.SimpleNamespace(Connection=Connection,SSLConnection=SSLConnection,UnixDomainSocketConnection=UnixDomainSocketConnection)
sys.modules['docassemble.webapp.daredis']=types.SimpleNamespace(r=Redis())
point=fault.read_text()
original_open,original_fdopen,original_fsync,original_link,original_replace=os.open,os.fdopen,os.fsync,os.link,os.replace
phase='initial' if payload['action']=='provision' else 'revoke'
def stop():
    record('fault:'+point);os._exit(71)
def context_fd(fd):
    try: return Path(os.readlink('/proc/self/fd/'+str(fd))).name.startswith('.terminal-credential-context-')
    except OSError: return False
def open_file(name,flags,*args,**kwargs):
    fd=original_open(name,flags,*args,**kwargs)
    if flags & os.O_CREAT and str(name).startswith('.terminal-credential-context-') and point==phase+'-created': stop()
    return fd
def fdopen(fd,*args,**kwargs):
    output=original_fdopen(fd,*args,**kwargs)
    if context_fd(fd) and point==phase+'-partial':
        class Partial:
            def __enter__(self):return self
            def __exit__(self,*args):output.close()
            def write(self,raw):output.write(raw[:len(raw)//2]);output.flush();stop()
        return Partial()
    return output
def fsync(fd):
    if context_fd(fd) and point==phase+'-fsync-error': record('fault:'+point);raise OSError('context fsync fault')
    original_fsync(fd)
    if context_fd(fd) and point==phase+'-fsync': stop()
    directory=base/payload['credential']['binding']['run_id']
    if point=='revoke-origins-response' and payload['action']=='revoke' and (directory/'credential-revoke-origins.json').exists(): stop()
def link(source,destination,**kwargs):
    original_link(source,destination,**kwargs)
    if destination=='terminal-credential-context.json' and point=='initial-link': stop()
def replace(source,destination,**kwargs):
    if destination=='terminal-credential-context.json' and point=='revoke-before-replace': record('fault:'+point);raise OSError('context replace fault')
    original_replace(source,destination,**kwargs)
    if destination=='terminal-credential-context.json' and point=='revoke-after-replace': stop()
os.open,os.fdopen,os.fsync,os.link,os.replace=open_file,fdopen,fsync,link,replace
real_operate=c.operate
def operate(*args):
    def snapshot(phase):
        with observations.open('a') as output:
            output.write(json.dumps(dict(pid=os.getpid(),action=payload['action'],phase=phase,origins=origins),sort_keys=True)+'\n')
    snapshot('before')
    result=real_operate(*args)
    snapshot('after')
    return result
c.operate=operate
result=c.configured_operation(payload,h,payload['sources'],origins)
sys.stdout.buffer.write(c.canonical(result));sys.stdout.buffer.flush()
'''


@pytest.fixture
def configured_cleanup(armed, tmp_path, monkeypatch, request):
    if os.geteuid() != 0: pytest.skip('root-private configured cleanup/guardian')
    import pwd
    import sys
    from docassemble_executor import authority as child_authority
    from docassemble_executor.admission import Admission
    worker = armed
    monkeypatch.setenv('DA_ENVIRONMENT_USER', 'nobody')
    original = worker.control.proof['authority']
    digest = original['published_bundle']['digest']
    retained_store = tmp_path / 'retained-store'; retained_store.mkdir()
    worker_retained_copy(Path(os.environ['DA_DURABLE_WORK_STORE']) / digest,
                         retained_store / digest, pwd.getpwnam('nobody'))
    monkeypatch.setenv('DA_DURABLE_WORK_STORE', str(retained_store))
    monkeypatch.setattr(producer, 'REPOSITORY', ROOT)
    chain = worker.helper.ControlResumptionChain
    monkeypatch.setattr(worker.helper, 'ControlResumptionChain', lambda value, **kwargs: chain(value, worker.base, **kwargs))
    Admission(worker.control.paths.state_dir).open(consumers=True)
    database = tmp_path / 'sqlite.db'
    source = worker.control.authority.engine.raw_connection(); destination = sqlite3.connect(database)
    source.driver_connection.backup(destination); destination.close(); source.close()
    store = tmp_path / 'redis-double.json'; store.write_text('{}'); store.chmod(0o600)
    trace = tmp_path / 'native-trace.txt'; trace.write_text('')
    fault = tmp_path / 'fault.txt'; fault.write_text('')
    code = tmp_path / 'code'; code.mkdir()
    sources = dict(worker.authorization['producer_sources'])
    for name in ('docassemble_webapp/docassemble/webapp/api/helpers.py', 'docassemble_webapp/docassemble/webapp/utils/api_key.py'):
        path = code / 'sources' / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes((ROOT / name).read_bytes())
        assert hashlib.sha256(path.read_bytes()).hexdigest() == sources[name]
    script = tmp_path / 'native_configured_cleanup.py'; script.write_text(NATIVE_CONFIGURED_CLEANUP)
    # SourceFileLoader must resolve inside the actual sys.prefix, just as in the
    # runtime helper. No synthetic origins, sys.prefix override or cached writer.
    runtime = Path(tempfile.mkdtemp(prefix='credential-firstparty-', dir=sys.prefix))
    request.addfinalizer(lambda: shutil.rmtree(runtime))
    runtime_material, expected_origins = {}, {}
    for module_name, name in RUNTIME_FIRSTPARTY_SOURCES.items():
        relative = name.split('/', 1)[1]
        path = runtime / relative; path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes((ROOT / name).read_bytes())
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        runtime_material[path.relative_to(Path(sys.prefix).resolve()).as_posix()] = digest
        expected_origins[module_name] = {'origin': str(path), 'sha256': digest}
    material = tmp_path / 'runtime-material.json'; material.write_bytes(producer.canonical(runtime_material))
    observations = tmp_path / 'runtime-observations.jsonl'; observations.write_text('')
    runner, module = fixed_runner(), host()
    external = DockerBoundary(module); external.binding = worker.binding
    external.rows['Id'] = worker.binding['container_id']
    real_guarded = child_authority.guarded_popen
    commands = []
    def guarded(command, lock_fd, extra_fds=(), **kwargs):
        commands.append(command)
        assert str(worker.directory / 'lock') in {os.readlink('/proc/self/fd/' + str(fd)) for fd in extra_fds}
        return real_guarded([sys.executable, '-B', str(script), str(PREPARATION), str(worker.base),
                             str(database), str(store), str(trace), str(fault), str(code), str(runtime),
                             str(material), str(observations)], lock_fd, extra_fds=extra_fds, **kwargs)
    monkeypatch.setattr(child_authority, 'guarded_popen', guarded)
    manifest = {'producer_sources': sources}
    exports, responses, secrets, issued_records = [], [], [], []
    def run(argv, **kwargs):
        if '-i' in argv:
            action = json.loads(kwargs['input'])['action']
            if action in ('provision', 'revoke'):
                result = runner.handle({'action': action, 'binding': worker.binding}, producer, worker.helper, worker.control.paths, manifest)
                responses.append(result)
                if action == 'provision':
                    secrets.append(json.loads((worker.directory / 'terminal-credential.json').read_bytes())['api_key'])
                    issued_records.append(store.read_bytes())
                    raise RuntimeError('lost provisioning response')
                return subprocess.CompletedProcess(argv, 0, producer.canonical(result).decode(), '')
        if argv[:2] == ['docker', 'cp'] or 'tar' in argv:
            assert json.loads(store.read_text()) == {} and not (worker.directory / 'terminal-credential.json').exists()
            exports.append(argv)
            if 'tar' in argv:
                stream = io.BytesIO()
                with tarfile.open(fileobj=stream, mode='w'): pass
                return subprocess.CompletedProcess(argv, 0, stream.getvalue(), b'')
            return subprocess.CompletedProcess(argv, 0, '', '')
        return external(argv, **kwargs)
    monkeypatch.setattr(module, 'capture_boot_diagnostics', lambda *args: None)
    return SimpleNamespace(worker=worker, runner=runner, module=module, external=external,
                 run=run, fault=fault, store=store, trace=trace, commands=commands,
                 exports=exports, responses=responses, secrets=secrets, issued_records=issued_records,
                 script=script, material=material, expected_origins=expected_origins,
                 observations=observations, evidence=tmp_path / 'evidence')


def defer_initial_cleanup(w):
    def run(argv, **kwargs):
        if '-i' in argv and json.loads(kwargs['input'])['action'] == 'revoke':
            raise RuntimeError('cleanup response unavailable')
        return w.run(argv, **kwargs)
    return run


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('point', [
    'initial-created', 'initial-partial', 'initial-fsync-error', 'initial-fsync', 'initial-link',
    'revoke-created', 'revoke-partial', 'revoke-fsync-error', 'revoke-fsync',
    'revoke-before-replace', 'revoke-after-replace', 'revoke-origins-response',
])
def test_configured_cleanup_actual_publication_fault_and_outer_recovery(configured_cleanup, point):
    w = configured_cleanup; w.evidence.mkdir()
    # Clear a one-shot initial fault for the host's automatic fixed cleanup.
    if point.startswith('initial'):
        w.fault.write_text(point)
        run = w.run
        def initial_run(argv, **kwargs):
            if '-i' in argv and json.loads(kwargs['input'])['action'] == 'revoke': w.fault.write_text('')
            return run(argv, **kwargs)
        with pytest.raises(AssertionError, match='helper refused'):
            w.module.restart_control(initial_run, w.evidence, w.worker.binding['container_id'], w.worker.binding, 'image')
        assert len(w.exports) == 3
        assert len(w.commands) == 2, 'fault must leave a real context publication for guarded recovery'
        assert not json.loads(w.store.read_text()) and 'set' not in w.trace.read_text() and 'generate' not in w.trace.read_text()
        assert w.responses[-1]['credential_created'] is False
    else:
        w.fault.write_text(point)
        with pytest.raises(RuntimeError, match='private exports blocked'):
            w.module.restart_control(w.run, w.evidence, w.worker.binding['container_id'], w.worker.binding, 'image')
        assert not w.exports and not json.loads(w.store.read_text())
        trace = w.trace.read_text().splitlines()
        assert trace.count('set') == 1 and trace.count('delete') == 1
        assert trace.index('delete') < trace.index('lookup-absent', trace.index('delete')) < trace.index('fault:' + point)
        escrow = w.worker.directory / 'terminal-credential.json'
        secret = w.secrets[0]
        origins = w.worker.directory / 'credential-revoke-origins.json'
        origin_raw = origins.read_bytes() if origins.exists() else None
        origin_inode = origins.stat().st_ino if origins.exists() else None
        w.fault.write_text('')
        recovered = w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')
        assert recovered == {'revoked': True, 'unlinked': True, 'credential_created': True}
        assert not escrow.exists() and not json.loads(w.store.read_text())
        if origin_raw is not None:
            assert origins.read_bytes() == origin_raw and origins.stat().st_ino == origin_inode
        w.module.preserve_failed_stage(w.run, w.evidence, 'control', 'recovered', private_safe=True)
        assert len(w.exports) == 3
        if secret is not None:
            assert secret not in str(w.responses) + str(w.commands) + w.trace.read_text()
            assert all(secret.encode() not in p.read_bytes() for p in w.evidence.rglob('*') if p.is_file())
    assert 'fault:' + point in w.trace.read_text().splitlines()
    assert not [p for p in w.worker.directory.iterdir() if p.name.startswith('.terminal-credential-context')]
    # No reissue or rearm after failed capture; cleanup itself can replay.
    with pytest.raises(AssertionError, match='helper refused'):
        w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'provision')
    assert w.trace.read_text().count('generate') == (0 if point.startswith('initial') else 1)
    assert not [p for p in w.worker.directory.iterdir() if p.name.startswith('.terminal-credential-context')]
    assert w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')['revoked'] is True
    assert w.external.restarts == 0
    assert not (w.evidence / 'control-restart-binding.json').exists()
    assert not (w.worker.directory / 'resumption-complete.json').exists()
    # Failed capture stays failed: recovery is cleanup/export eligibility only.
    assert (w.worker.directory / 'authorization.started').exists()
    assert all((w.worker.directory / name).read_bytes() == raw for name, raw in w.worker.records.items())


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('artifact', ['temporary', 'origins', 'link-pair'])
@pytest.mark.parametrize('corruption', ['foreign', 'malformed', 'symlink', 'hardlink', 'owner', 'mode'])
def test_configured_cleanup_unsafe_recovery_artifacts_failclosed(configured_cleanup, artifact, corruption):
    w = configured_cleanup; w.evidence.mkdir()
    point = {'temporary': 'revoke-fsync', 'origins': 'revoke-origins-response', 'link-pair': 'initial-link'}[artifact]
    w.fault.write_text(point)
    with pytest.raises((AssertionError, RuntimeError)):
        w.module.restart_control(defer_initial_cleanup(w) if artifact == 'link-pair' else w.run,
                                 w.evidence, w.worker.binding['container_id'], w.worker.binding, 'image')
    assert not w.exports
    directory = w.worker.directory
    if artifact == 'origins': path = directory / 'credential-revoke-origins.json'
    else: path = next(p for p in directory.iterdir() if p.name.startswith('.terminal-credential-context'))
    # A link-pair content mutation changes both names, as a real alias would.
    if corruption == 'foreign':
        value = json.loads(path.read_bytes())
        if artifact == 'origins': value['foreign'] = {'origin': '/foreign', 'sha256': 'b' * 64}
        else: value['context']['authorization_sha256'] = 'b' * 64
        path.write_bytes(producer.canonical(value))
    elif corruption == 'malformed': path.write_bytes(b'{malformed')
    elif corruption == 'symlink':
        target = w.evidence / 'unrelated'; target.write_bytes(path.read_bytes()); target.chmod(0o600)
        path.unlink(); path.symlink_to(target)
    elif corruption == 'hardlink': os.link(path, w.evidence / 'unrelated-alias')
    elif corruption == 'owner': os.chown(path, 65534, 65534)
    else: path.chmod(0o644)
    before = path.lstat(); raw = path.read_bytes()
    w.fault.write_text('')
    with pytest.raises((AssertionError, OSError, ValueError)):
        w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')
    assert not w.exports
    after = path.lstat()
    assert (before.st_dev, before.st_ino, before.st_mode, before.st_uid) == (after.st_dev, after.st_ino, after.st_mode, after.st_uid)
    assert path.read_bytes() == raw


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('corruption', ['wrong-name', 'multiple', 'legacy-empty', 'legacy-partial', 'bad-lifetime', 'namespace'])
def test_configured_cleanup_initial_hint_requires_exact_authenticated_target(configured_cleanup, corruption):
    w = configured_cleanup; w.evidence.mkdir(); w.fault.write_text('initial-created')
    with pytest.raises((AssertionError, RuntimeError)):
        w.module.restart_control(defer_initial_cleanup(w), w.evidence, w.worker.binding['container_id'], w.worker.binding, 'image')
    assert not w.exports
    path = next(p for p in w.worker.directory.iterdir() if p.name.startswith('.terminal-credential-context-'))
    if corruption == 'wrong-name': path = path.rename(path.with_name(path.name[:-64] + 'b' * 64))
    elif corruption == 'multiple':
        other = path.with_name(path.name[:-64] + 'b' * 64); other.write_bytes(b''); other.chmod(0o600)
    elif corruption.startswith('legacy'):
        path = path.rename(path.with_name('.terminal-credential-context'))
        path.write_bytes(b'' if corruption == 'legacy-empty' else b'{"context":')
    elif corruption == 'bad-lifetime':
        issued, _, digest = path.name.removeprefix('.terminal-credential-context-').split('-')
        path = path.rename(path.with_name('.terminal-credential-context-' + issued + '-' + issued + '-' + digest))
    else:
        # Valid bytes/name for the original SQL namespace, changed helper target.
        # Editing the service double is a test-only effective namespace change.
        w.script.write_text(w.script.read_text().replace("dbtableprefix='proof_'", "dbtableprefix='foreign_'"))
    raw = path.read_bytes(); inode = path.lstat().st_ino
    w.fault.write_text('')
    with pytest.raises((AssertionError, OSError, ValueError)):
        w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')
    assert path.read_bytes() == raw and path.lstat().st_ino == inode
    assert not w.exports and 'set' not in w.trace.read_text()


def test_dynamic_context_temporary_export_filter_and_archive_guard(tmp_path):
    module = host(); name = '.terminal-credential-context-1-2-' + 'a' * 64
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as archive:
        entry = tarfile.TarInfo('run/' + name); entry.size = 2; archive.addfile(entry, io.BytesIO(b'{}'))
    calls = []
    def run(argv, **kwargs):
        calls.append(argv); return subprocess.CompletedProcess(argv, 0, stream.getvalue(), b'')
    with pytest.raises(AssertionError): module.copy_private_control(run, tmp_path, 'control', tmp_path / 'copy')
    assert '--exclude=.terminal-credential-context-*' in calls[0]
    assert not (tmp_path / 'copy').exists()


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('changed', ['secret', 'redis', 'sql'])
def test_configured_cleanup_stranded_revoke_context_checked_before_actual_lookup(configured_cleanup, changed):
    w = configured_cleanup; w.evidence.mkdir(); w.fault.write_text('revoke-fsync')
    with pytest.raises(RuntimeError, match='private exports blocked'):
        w.module.restart_control(w.run, w.evidence, w.worker.binding['container_id'], w.worker.binding, 'image')
    original_script = w.script.read_text()
    old, new = {'secret': ("secretkey':'source-fixture-secret'", "secretkey':'foreign-secret'"),
                'redis': ("host='redis.service.double'", "host='foreign.redis'"),
                'sql': ("dbtableprefix='proof_'", "dbtableprefix='foreign_'")}[changed]
    w.script.write_text(original_script.replace(old, new))
    private = {p.name: p.read_bytes() for p in w.worker.directory.iterdir() if 'terminal-credential' in p.name}
    before = w.trace.read_text().splitlines(); w.fault.write_text('')
    with pytest.raises(AssertionError, match='helper refused'):
        w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')
    after = w.trace.read_text().splitlines()[len(before):]
    assert len(after) == 1 and after[0].startswith('error:AssertionError:'), 'context mismatch must precede Redis lookup'
    assert not w.exports and {p.name: p.read_bytes() for p in w.worker.directory.iterdir() if 'terminal-credential' in p.name} == private
    w.script.write_text(original_script)
    assert w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')['unlinked'] is True
    assert not json.loads(w.store.read_text())


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_configured_cleanup_stranded_temporary_never_bypasses_actual_absence(configured_cleanup):
    w = configured_cleanup; w.evidence.mkdir(); w.fault.write_text('revoke-fsync')
    with pytest.raises(RuntimeError, match='private exports blocked'):
        w.module.restart_control(w.run, w.evidence, w.worker.binding['container_id'], w.worker.binding, 'image')
    # The same authenticated namespace again contains the exact original row.
    # A no-op writer must fail actual absence, not trust the stranded tombstone.
    w.store.write_bytes(w.issued_records[0]); w.fault.write_text('revoke-delete-noop')
    private = {p.name: p.read_bytes() for p in w.worker.directory.iterdir() if 'terminal-credential' in p.name}
    with pytest.raises(AssertionError, match='helper refused'):
        w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')
    assert json.loads(w.store.read_text()) and not w.exports
    assert {p.name: p.read_bytes() for p in w.worker.directory.iterdir() if 'terminal-credential' in p.name} == private
    assert w.trace.read_text().splitlines()[-3:-1] == ['delete-noop', 'lookup-present']
    w.fault.write_text('')
    assert w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')['unlinked'] is True
    assert not json.loads(w.store.read_text()) and w.trace.read_text().splitlines().count('delete') == 2


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('point', ['revoke-fsync', 'revoke-after-replace'])
def test_configured_cleanup_initial_completion_crash_replays_without_issuance(configured_cleanup, point):
    w = configured_cleanup; w.evidence.mkdir(); w.fault.write_text('initial-partial')
    with pytest.raises(RuntimeError, match='private exports blocked'):
        w.module.restart_control(defer_initial_cleanup(w), w.evidence, w.worker.binding['container_id'], w.worker.binding, 'image')
    w.fault.write_text(point)
    with pytest.raises(AssertionError, match='helper refused'):
        w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')
    w.fault.write_text('')
    assert w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke') == {
        'revoked': True, 'unlinked': True, 'credential_created': False}
    assert w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')['credential_created'] is False
    assert 'generate' not in w.trace.read_text() and 'set' not in w.trace.read_text() and not json.loads(w.store.read_text())
    saved = json.loads((w.worker.directory / 'terminal-credential-context.json').read_bytes())
    assert saved['revoked'] is True and saved['credential_sha256'] is None
    with pytest.raises(AssertionError, match='helper refused'):
        w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'provision')
    assert all((w.worker.directory / name).read_bytes() == raw for name, raw in w.worker.records.items())


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('point', ['initial-fsync', 'initial-link'])
def test_configured_cleanup_exact_canonical_legacy_context_recovery(configured_cleanup, point):
    w = configured_cleanup; w.evidence.mkdir(); w.fault.write_text(point)
    with pytest.raises(RuntimeError, match='private exports blocked'):
        w.module.restart_control(defer_initial_cleanup(w), w.evidence, w.worker.binding['container_id'], w.worker.binding, 'image')
    temporary = next(p for p in w.worker.directory.iterdir() if p.name.startswith('.terminal-credential-context-'))
    temporary.rename(temporary.with_name('.terminal-credential-context'))
    w.fault.write_text('')
    assert w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')['credential_created'] is False
    assert not (w.worker.directory / '.terminal-credential-context').exists()
    assert 'generate' not in w.trace.read_text() and not json.loads(w.store.read_text())


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_runtime_source_loaders_real_delete_lost_response_tombstone_replay(configured_cleanup):
    """Fresh real-loader processes must not depend on a lazy writer import."""
    w = configured_cleanup; w.evidence.mkdir(); w.fault.write_text('revoke-origins-response')
    with pytest.raises(RuntimeError, match='private exports blocked'):
        w.module.restart_control(w.run, w.evidence, w.worker.binding['container_id'], w.worker.binding, 'image')
    assert not w.exports and not json.loads(w.store.read_text())
    assert not (w.worker.directory / 'terminal-credential.json').exists()
    saved = json.loads((w.worker.directory / 'terminal-credential-context.json').read_bytes())
    assert saved['revoked'] is True and saved['credential_sha256'] is not None
    origins = w.worker.directory / 'credential-revoke-origins.json'
    raw, inode = origins.read_bytes(), origins.stat().st_ino
    assert raw == producer.canonical(w.expected_origins)
    before_trace = w.trace.read_text().splitlines()
    assert before_trace.count('writer-lock') == 2  # genuine provision and delete
    assert before_trace.count('set') == before_trace.count('delete') == 1
    w.fault.write_text('')
    # This exact authenticated outer-runner call fails on the original source:
    # operate succeeds without a writer, then exact origin equality refuses.
    assert w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke') == {
        'revoked': True, 'unlinked': True, 'credential_created': True}
    assert origins.read_bytes() == raw and origins.stat().st_ino == inode
    assert w.trace.read_text().splitlines() == before_trace, 'tombstone replay invoked writer/storage'
    rows = [json.loads(line) for line in w.observations.read_text().splitlines()]
    assert len(rows) == 6 and len({row['pid'] for row in rows}) == 3
    assert [(row['action'], row['phase']) for row in rows] == [
        ('provision', 'before'), ('provision', 'after'), ('revoke', 'before'),
        ('revoke', 'after'), ('revoke', 'before'), ('revoke', 'after')]
    assert all(row['origins'] == w.expected_origins for row in rows), 'execution-dependent firstparty closure'
    w.module.preserve_failed_stage(w.run, w.evidence, 'control', 'recovered', private_safe=True)
    assert len(w.exports) == 3  # export only after authenticated cleanup confirmation
    secret = w.secrets[0]
    assert secret not in str(w.responses) + str(w.commands) + w.trace.read_text() + w.observations.read_text()
    assert all(secret.encode() not in p.read_bytes() for p in w.evidence.rglob('*') if p.is_file())
    assert all((w.worker.directory / name).read_bytes() == value for name, value in w.worker.records.items())
    assert w.external.restarts == 0 and not (w.worker.directory / 'resumption-complete.json').exists()


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
def test_runtime_source_loaders_no_key_cleanup_eager_imports_without_writer(configured_cleanup):
    w = configured_cleanup; w.evidence.mkdir(); w.fault.write_text('initial-created')
    with pytest.raises(RuntimeError, match='private exports blocked'):
        w.module.restart_control(defer_initial_cleanup(w), w.evidence, w.worker.binding['container_id'], w.worker.binding, 'image')
    assert not w.exports
    w.fault.write_text('')
    assert w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke') == {
        'revoked': True, 'unlinked': True, 'credential_created': False}
    assert w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')['credential_created'] is False
    rows = [json.loads(line) for line in w.observations.read_text().splitlines()]
    assert len({row['pid'] for row in rows}) == 3
    assert all(row['origins'] == w.expected_origins for row in rows)
    assert not {'writer-lock', 'generate', 'set', 'delete'} & set(w.trace.read_text().splitlines())
    assert not json.loads(w.store.read_text()) and not (w.worker.directory / 'terminal-credential.json').exists()


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('corruption', ['missing', 'digest'])
def test_runtime_source_loaders_stale_origins_exact_equality_refuses(configured_cleanup, corruption):
    w = configured_cleanup; w.evidence.mkdir(); w.fault.write_text('revoke-origins-response')
    with pytest.raises(RuntimeError, match='private exports blocked'):
        w.module.restart_control(w.run, w.evidence, w.worker.binding['container_id'], w.worker.binding, 'image')
    path = w.worker.directory / 'credential-revoke-origins.json'
    value = json.loads(path.read_bytes())
    if corruption == 'missing': value.pop('docassemble.webapp.users.managed')
    else: value['docassemble.webapp.users.managed']['sha256'] = 'b' * 64
    path.write_bytes(producer.canonical(value)); raw, inode = path.read_bytes(), path.stat().st_ino
    w.fault.write_text('')
    with pytest.raises(AssertionError, match='helper refused'):
        w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'revoke')
    assert path.read_bytes() == raw and path.stat().st_ino == inode and not w.exports
    assert w.trace.read_text().splitlines().count('writer-lock') == 2


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('corruption', ['missing', 'digest'])
def test_runtime_source_loaders_writer_closure_requires_pinned_material(configured_cleanup, corruption):
    w = configured_cleanup; w.evidence.mkdir()
    value = json.loads(w.material.read_bytes())
    path = Path(w.expected_origins['docassemble.webapp.users.managed']['origin'])
    import sys
    name = path.relative_to(Path(sys.prefix).resolve()).as_posix()
    if corruption == 'missing': value.pop(name)
    else: value[name] = 'b' * 64
    w.material.write_bytes(producer.canonical(value))
    with pytest.raises(AssertionError, match='helper refused'):
        w.module.fixed_operation(w.run, w.worker.binding['container_id'], w.worker.binding, 'provision')
    assert not w.observations.read_text(), 'unverified firstparty reached operate'
    assert not w.exports and not json.loads(w.store.read_text())
    assert not (w.worker.directory / 'terminal-credential-context.json').exists()
