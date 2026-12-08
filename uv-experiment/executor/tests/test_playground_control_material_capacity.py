"""Material-only capacity across the real producer, authenticated reads and pipes."""
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import pwd
import subprocess
import sys
from types import SimpleNamespace

import pytest

from playground_overlay_fixture import ROOT, load
from docassemble_executor import resumption_capture as producer
from docassemble_executor.preparation import digest
from docassemble_executor.registry_builder import verify_retained
PREPARATION = ROOT / 'uv-experiment/preparation'
load('playground_control_handoff', PREPARATION / 'playground_control_handoff.py')
load('playground_control_retained', PREPARATION / 'playground_control_retained.py')
from playground_control_handoff import (
    MAX_BYTES, MAX_MATERIAL_BYTES, MAX_CREDENTIAL_INPUT_BYTES,
    MAX_MATERIAL_DIAGNOSTIC_BYTES, MaterialObservation, canonical,
    material_json, validate_material, credential_envelope_size, credential_input,
)
from playground_control_retained import retained_read

HASH = 'a' * 64


@pytest.fixture(autouse=True)
def preparation_source_path(monkeypatch):
    monkeypatch.syspath_prepend(str(PREPARATION))
    existing = set(sys.modules)
    yield
    # Do not retain an unpatched live verify_environment binding across existing
    # fixture-owned imports; the original suites establish their own source seams.
    for name in set(sys.modules) - existing:
        if name.startswith('playground_control_'): sys.modules.pop(name, None)


def sized_material(size):
    # A valid long relative key tests canonical capacity, not whitespace padding.
    overhead = len(canonical({'p': HASH})) - 1
    return {'p' * (size - overhead): HASH}


@pytest.mark.parametrize('size', [MAX_BYTES + 1, MAX_MATERIAL_BYTES])
def test_material_json_canonical_capacity(size):
    material = sized_material(size)
    raw = canonical(material)
    assert len(raw) == size
    assert material_json(raw) == material
    assert validate_material(material) is material


def test_material_json_raw_and_canonical_overlimits():
    at_limit = canonical(sized_material(MAX_MATERIAL_BYTES))
    assert material_json(at_limit)
    with pytest.raises(AssertionError): material_json(at_limit + b' ')
    with pytest.raises(AssertionError): validate_material(sized_material(MAX_MATERIAL_BYTES + 1))
    # Escaped non-ASCII expands under the unchanged canonical encoder.
    expanded = {'é' * (MAX_MATERIAL_BYTES // 4): HASH}
    raw = json.dumps(expanded, ensure_ascii=False).encode()
    assert len(raw) < MAX_MATERIAL_BYTES
    with pytest.raises(AssertionError): material_json(raw)


@pytest.mark.parametrize('raw', [
    b'{"p":"' + HASH.encode() + b'","p":"' + HASH.encode() + b'"}',
    b'{"p":NaN}', b'{"p":Infinity}', b'{"p":1e9999}', b'[]', b'null',
    b'{"p":[]}', b'{"p":1}', b'{"p":true}', b'{"p":[["bad"]]}',
    b'{"/absolute":"' + HASH.encode() + b'"}',
    b'{"a/../b":"' + HASH.encode() + b'"}', b'{"":"bad"}',
    b'{".":"' + HASH.encode() + b'"}', b'{"p":"short"}',
    b'{"p":"' + b'A' * 64 + b'"}',
])
def test_material_json_rejects_unsafe_schema(raw):
    with pytest.raises((AssertionError, ValueError)): material_json(raw)


def test_material_json_preserves_all_entries_and_hashes_at_observed_scale():
    material = {f'lib/python3.14/site-packages/fixture/{number:05d}.py': [HASH, 'b' * 64, HASH]
                for number in range(26552)}
    raw = canonical(material)
    assert MAX_BYTES < len(raw) < MAX_MATERIAL_BYTES
    assert material_json(raw) == material
    # Reproduce the reported representation scale independently of its authority.
    material = {f'p/{number:05d}': HASH for number in range(26552)}
    missing = 3685809 - len(json.dumps(material, sort_keys=True).encode())
    material['p/00000' + 'x' * missing] = material.pop('p/00000')
    raw = json.dumps(material, sort_keys=True).encode()
    assert len(raw) == 3685809 and len(material) == 26552
    assert material_json(raw) == material


def test_credential_input_components_cannot_borrow_capacity():
    material = sized_material(MAX_MATERIAL_BYTES)
    payload = {'action': 'provision', 'runtime_material': material, 'padding': ''}
    overhead = credential_envelope_size(payload)
    payload['padding'] = 'x' * (MAX_BYTES - overhead)
    raw = credential_input(payload)
    assert credential_envelope_size(payload) == MAX_BYTES
    assert len(raw) == MAX_CREDENTIAL_INPUT_BYTES - 4
    assert len(raw) > MAX_MATERIAL_BYTES
    with pytest.raises(AssertionError): credential_input(dict(payload, padding=payload['padding'] + 'x'))
    with pytest.raises(AssertionError): credential_input(dict(payload, runtime_material=sized_material(MAX_MATERIAL_BYTES + 1)))
    payload = {'runtime_material': {}, 'padding': 'x' * MAX_BYTES}
    assert len(canonical(payload)) < MAX_CREDENTIAL_INPUT_BYTES
    with pytest.raises(AssertionError): credential_input(payload)


BUILDER = r'''
import base64,csv,hashlib,io,json,os,pwd,shutil,sys,zipfile
from pathlib import Path
root,work,count,with_source=Path(sys.argv[1]),Path(sys.argv[2]),int(sys.argv[3]),int(sys.argv[4])
sys.path[:0]=[str(root/'docassemble_base'),str(root/'uv-experiment/executor/src'),str(root/'uv-experiment/preparation')]
import importlib.machinery
importlib.machinery.SourceFileLoader.get_code=lambda loader,name:compile(Path(loader.get_filename(name)).read_bytes(),loader.get_filename(name),'exec',dont_inherit=True)
if os.geteuid()==0:
    account=pwd.getpwuid(root.stat().st_uid);os.setgroups([]);os.setgid(account.pw_gid);os.setuid(account.pw_uid)
else: account=pwd.getpwuid(os.geteuid())
os.environ['DA_ENVIRONMENT_USER']=account.pw_name
assert os.geteuid()!=0
# No subprocess, network, solver, package installer or service can run here.
def audit(event,args):
    if event.startswith(('subprocess.','socket.','os.exec','os.spawn')) or event=='os.system':
        raise RuntimeError('native builder service/process tripwire')
sys.addaudithook(audit)
import tomli_w
from docassemble.base.managed_python import python_requires,python_target,python_site_packages
from docassemble_executor.registry_builder import RegistryBuilder,verify_retained
from playground_control_retained import retained_read
from playground_control_handoff import material_json
wheel=work/'fixture-1.0-py3-none-any.whl'
entries={'fixture-1.0.dist-info/METADATA':b'Metadata-Version: 2.1\nName: fixture\nVersion: 1.0\n',
         'fixture-1.0.dist-info/WHEEL':b'Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n'}
entries.update({f'fixture/data/{i:05d}.txt':b'payload' for i in range(count)})
if with_source: entries['docassemble/capacity.py']=b'CAPACITY_SOURCE = True\n'
record=[]
for name,raw in entries.items():
    record.append((name,'sha256='+base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip('='),len(raw)))
record.append(('fixture-1.0.dist-info/RECORD','',''))
text=io.StringIO();csv.writer(text).writerows(record);entries[record[-1][0]]=text.getvalue().encode()
with zipfile.ZipFile(wheel,'w') as archive:
    for name,raw in entries.items():archive.writestr(name,raw)
builder=RegistryBuilder(work/'store')
lock={'version':1,'revision':3,'requires-python':python_requires(),'package':[
 {'name':'managed-candidate','version':'0','source':{'virtual':'.'},'dependencies':[{'name':'fixture'}]},
 {'name':'fixture','version':'1.0','source':{'path':'wheels/'+wheel.name}}]}
def run(arguments,project,cache,venv):
    assert arguments[0] in ('lock','sync')
    cache.mkdir(exist_ok=True);(venv/'bin').mkdir(parents=True,exist_ok=True)
    if arguments[0]=='lock':(project/'uv.lock').write_text(tomli_w.dumps(lock))
    else:
        site=venv/python_site_packages();site.mkdir(parents=True,exist_ok=True)
        with zipfile.ZipFile(wheel) as archive:archive.extractall(site)
        if '--offline' in arguments:
            shutil.copytree(venv,work/'runtime')
builder._run=run
inputs={'baseline':{'target':python_target(),'desired_inventory':{},'runtime':{'kind':'normal','inventory':{}}},
        'contributions':[],'requirement':{'declaration':'fixture==1.0'},'ownership_effects':{}}
result=builder._solve(inputs,operation='add',core={'fixture':{'version':'1.0','source_digest':hashlib.sha256(wheel.read_bytes()).hexdigest()}},requirements=['fixture==1.0'],image_wheels={'fixture':wheel},
 local_artifacts={},direct_sources={},authorizations={},seed_parent=None,validate_result=False,materialize=True)
digest=result['bundle']['digest'];directory=builder.store/digest
verify_retained(directory,digest)
raw=retained_read(directory,digest,'installed-material.json');material_json(raw)
assert retained_read(directory,digest,'inventory.json')
print(json.dumps({'result':result,'size':len(raw),'uid':account.pw_uid,'account':account.pw_name}))
'''


def actual_builder(tmp_path, count, with_source=False):
    if os.geteuid() == 0 and ROOT.stat().st_uid == 0:
        pytest.skip('requires non-root worker material capacity')
    work = tmp_path / ('native-builder-' + str(count) + '-' + str(int(with_source)))
    work.mkdir(mode=0o777); work.chmod(0o777)
    for parent in tmp_path.parents:
        if str(parent).startswith('/tmp/'): parent.chmod(0o755)
    tmp_path.chmod(0o755)
    result = subprocess.run([sys.executable, '-I', '-B', '-c', BUILDER, str(ROOT), str(work), str(count), str(int(with_source))],
                            capture_output=True, timeout=120)
    assert result.returncode == 0, result.stderr.decode()
    value = json.loads(result.stdout)
    retained = work / 'store' / value['result']['bundle']['digest']
    return SimpleNamespace(work=work, retained=retained, runtime=work / 'runtime', **value)


@pytest.mark.parametrize('count, expected', [(1, 388), (20000, 2500263)])
def test_registry_builder_real_worker_material_capacity(tmp_path, monkeypatch, count, expected):
    case = actual_builder(tmp_path, count)
    monkeypatch.setenv('DA_ENVIRONMENT_USER', case.account)
    assert case.size == expected
    assert case.retained.stat().st_uid == case.uid != 0
    for name in ('manifest.json', 'inventory.json', 'installed-material.json'):
        info = (case.retained / name).stat()
        assert info.st_uid == case.uid and info.st_nlink == 1 and info.st_mode & 0o777 == 0o600
    verify_retained(case.retained, case.result['bundle']['digest'])
    assert material_json(retained_read(case.retained, case.result['bundle']['digest'], 'installed-material.json'))


@pytest.fixture
def worker_bundle(tmp_path, monkeypatch):
    # Native creation with no ownership repair, including exact raw capacity cases.
    account = pwd.getpwnam('nobody') if os.geteuid() == 0 else pwd.getpwuid(os.geteuid())
    monkeypatch.setenv('DA_ENVIRONMENT_USER', account.pw_name)
    work = tmp_path / 'worker'; work.mkdir(mode=0o777); work.chmod(0o777)
    for parent in [tmp_path, *tmp_path.parents]:
        if str(parent).startswith('/tmp/'): parent.chmod(0o755)
    def create(raw, inventory=b'{}', manifest_padding=0, mutation=''):
        source = r'''import hashlib,json,os,pwd,sys
from pathlib import Path
work=Path(sys.argv[1]);count=int(sys.argv[2]);invsize=int(sys.argv[3]);padding=int(sys.argv[4]);mutation=sys.argv[5]
if os.geteuid()==0:
 a=pwd.getpwnam('nobody');os.setgroups([]);os.setgid(a.pw_gid);os.setuid(a.pw_uid)
directory=work/'bundle';directory.mkdir(mode=0o700)
raw=b'{}'+b' '*(count-2);inventory=b'{}'+b' '*(invsize-2)
for name,raw in [('installed-material.json',raw),('inventory.json',inventory)]:
 p=directory/name;p.write_bytes(raw);p.chmod(0o600)
manifest={name:hashlib.sha256((directory/name).read_bytes()).hexdigest() for name in ('installed-material.json','inventory.json')}
p=directory/'manifest.json';p.write_bytes(json.dumps(manifest,sort_keys=True).encode()+b' '*padding);p.chmod(0o600)
if mutation=='links':os.link(directory/'installed-material.json',work/'alias')
if mutation=='mode':(directory/'installed-material.json').chmod(0o644)
if mutation=='symlink':
 p=directory/'installed-material.json';p.rename(work/'foreign');p.symlink_to(work/'foreign')
print(json.dumps(manifest))'''
        result = subprocess.run([sys.executable, '-I', '-B', '-c', source, str(work), str(len(raw)), str(len(inventory)), str(manifest_padding), mutation],
                                capture_output=True, timeout=20)
        assert result.returncode == 0, result.stderr.decode()
        manifest = json.loads(result.stdout)
        return work / 'bundle', digest(manifest)
    return create


@pytest.mark.parametrize('size', [MAX_MATERIAL_BYTES, MAX_MATERIAL_BYTES + 1])
def test_retained_read_raw_limit_with_valid_full_manifest(worker_bundle, size):
    directory, expected = worker_bundle(b'{}' + b' ' * (size - 2))
    verify_retained(directory, expected)
    observation = MaterialObservation('provision', 'runner')
    if size == MAX_MATERIAL_BYTES:
        assert material_json(retained_read(directory, expected, 'installed-material.json', observation)) == {}
    else:
        with pytest.raises(AssertionError): retained_read(directory, expected, 'installed-material.json', observation)
        data = json.loads(observation.failure_bytes())
        assert data['subcheck'] == 'file-size' and data['metadata']['material']['before']['size'] == size
        assert data['metadata']['material']['after'] is None
        assert data['sizes']['bytes_read'] == 0
        assert data['comparisons']['snapshot'] is None


@pytest.mark.parametrize('role', ['manifest', 'inventory', 'material'])
@pytest.mark.parametrize('failure', ['oversize', 'open'])
def test_retained_read_repeated_descriptor_attempt_resets_observations(worker_bundle, monkeypatch, role, failure):
    import playground_control_retained as retained
    directory, expected = worker_bundle(b'{}')
    selected = 'inventory.json' if role == 'inventory' else 'installed-material.json'
    observation = MaterialObservation('live', 'live')
    assert retained_read(directory, expected, selected, observation) == b'{}'
    assert observation.metadata[role]['after'] is not None
    assert observation.sizes['bytes_read'] == 2 and observation.comparisons['snapshot'] is True
    real_open = retained.os.open
    filename = {'manifest': 'manifest.json', 'inventory': 'inventory.json', 'material': 'installed-material.json'}[role]
    opens = []
    replacement = '''import os,pwd,sys
from pathlib import Path
path=Path(sys.argv[1]);size=int(sys.argv[2]);uid=path.parent.stat().st_uid
if os.geteuid()==0:
 account=pwd.getpwuid(uid);os.setgroups([]);os.setgid(account.pw_gid);os.setuid(uid)
path.rename(path.with_name('previous-file'))
with path.open('wb') as output:output.truncate(size)
path.chmod(0o600)
'''
    def open_file(path, *args, **kwargs):
        if path == filename:
            opens.append(True)
            if len(opens) == 2:
                if failure == 'open': raise FileNotFoundError('repeated open unavailable')
                result = subprocess.run([sys.executable, '-I', '-B', '-c', replacement, str(directory / filename),
                    str((MAX_MATERIAL_BYTES if role == 'material' else MAX_BYTES) + 1)], capture_output=True, timeout=10)
                assert result.returncode == 0, result.stderr.decode()
        return real_open(path, *args, **kwargs)
    monkeypatch.setattr(retained.os, 'open', open_file)
    with pytest.raises(AssertionError if failure == 'oversize' else FileNotFoundError):
        retained_read(directory, expected, selected, observation)
    data = json.loads(observation.failure_bytes())
    assert len(opens) == 2
    assert data['metadata'][role]['after'] is None
    if failure == 'open': assert data['metadata'][role]['before'] is None
    else:
        assert data['metadata'][role]['before']['size'] == (MAX_MATERIAL_BYTES if role == 'material' else MAX_BYTES) + 1
        assert data['metadata'][role]['before']['inode'] != (directory / 'previous-file').stat().st_ino
    assert data['sizes']['bytes_read'] == 0
    assert data['comparisons']['snapshot'] is None
    assert data['comparisons']['path_binding'] is None
    assert data['comparisons']['manifest_snapshot' if role == 'manifest' else 'selected_snapshot'] is None
    assert data['metadata']['parent']['after'] is data['metadata']['bundle']['after'] is None


@pytest.mark.parametrize('role', ['parent', 'bundle'])
def test_retained_read_reused_directory_open_resets_observations(worker_bundle, monkeypatch, role):
    import playground_control_retained as retained
    directory, expected = worker_bundle(b'{}')
    observation = MaterialObservation('live', 'live')
    retained_read(directory, expected, 'installed-material.json', observation)
    assert all(observation.metadata[name]['after'] is not None for name in ('parent', 'bundle', 'manifest', 'material'))
    if role == 'parent':
        monkeypatch.setattr(retained, '_open_directory', lambda path: (_ for _ in ()).throw(FileNotFoundError()))
    else:
        real_open = retained.os.open
        def open_directory(path, *args, **kwargs):
            if path == directory.name: raise FileNotFoundError()
            return real_open(path, *args, **kwargs)
        monkeypatch.setattr(retained.os, 'open', open_directory)
    with pytest.raises(FileNotFoundError): retained_read(directory, expected, 'installed-material.json', observation)
    data = json.loads(observation.failure_bytes())
    assert all(pair == {'before': None, 'after': None} for pair in data['metadata'].values())
    assert all(value is None for value in data['comparisons'].values())
    assert all(value is None for value in data['sizes'].values())


@pytest.mark.parametrize('role', ['manifest', 'inventory'])
def test_retained_nonmaterial_limits_unchanged(worker_bundle, role):
    directory, expected = worker_bundle(b'{}', inventory=b'{}' + b' ' * (MAX_BYTES - 1) if role == 'inventory' else b'{}',
                                         manifest_padding=MAX_BYTES if role == 'manifest' else 0)
    verify_retained(directory, expected)
    with pytest.raises(AssertionError): retained_read(directory, expected, 'inventory.json')


@pytest.mark.parametrize('mutation', ['links', 'mode', 'symlink'])
def test_retained_metadata_remains_closed(worker_bundle, mutation):
    directory, expected = worker_bundle(b'{}', mutation=mutation)
    with pytest.raises((AssertionError, OSError)): retained_read(directory, expected, 'installed-material.json')


NATIVE_HELPER = r'''
import importlib.machinery,importlib.util,json,sys
from contextlib import contextmanager
from pathlib import Path
prep,code,runtime=map(Path,sys.argv[1:])
importlib.machinery.SourceFileLoader.get_code=lambda loader,name:compile(Path(loader.get_filename(name)).read_bytes(),loader.get_filename(name),'exec',dont_inherit=True)
spec=importlib.util.spec_from_file_location('capacity_credentials',prep/'playground_control_credentials.py')
c=importlib.util.module_from_spec(spec);spec.loader.exec_module(c)
c.CODE=code
# Interpreter selection only is doubled for the disposable wheel runtime.
sys.prefix=str(runtime)
@contextmanager
def config(h):yield
c.descriptor_config=config
original=c.runtime_source_loaders
executed=[]
def install(root,material):
    assert len(c.canonical(material))>2*1024*1024
    executed.append('loader');return original(root,material)
c.runtime_source_loaders=install
def operation(payload,h,sources,origins):
    assert executed==['loader']
    path=runtime/'lib/python3.14/site-packages/docassemble/capacity.py'
    loader=importlib.machinery.SourceFileLoader('docassemble.capacity',str(path))
    namespace={};exec(loader.get_code('docassemble.capacity'),namespace)
    assert namespace['CAPACITY_SOURCE'] and 'docassemble.capacity' in origins
    return {'provisioned':True} if payload['action']=='provision' else {'revoked':True,'unlinked':True,'credential_created':False}
c.configured_operation=operation
raise SystemExit(c.entrypoint())
'''


@pytest.mark.skipif(os.geteuid() != 0, reason='genuine root fixed-source bootstrap and native guardian')
@pytest.mark.parametrize('action', ['provision', 'revoke'])
def test_registry_builder_large_material_runner_child_live_composition(tmp_path, monkeypatch, action):
    from docassemble_executor import authority
    from docassemble_executor.admission import Admission
    from playground_control_live import verify_live_material
    case = actual_builder(tmp_path, 20000, with_source=True)
    monkeypatch.setenv('DA_ENVIRONMENT_USER', case.account)
    monkeypatch.setenv('DA_DURABLE_WORK_STORE', str(case.work / 'store'))
    original = {'published_bundle': case.result['bundle'], 'receipt': {'inventory': {'fixture': '1.0'}}}
    paths = SimpleNamespace(state_dir=tmp_path / 'state', runtime_venv=case.runtime)
    Admission(paths.state_dir).open(consumers=True)
    before = (paths.state_dir / 'admission.json').read_bytes()
    verify_live_material(paths, original)
    code = tmp_path / 'code'; code.mkdir()
    sources = {}
    for name in ('handoff', 'diagnostics'):
        filename = 'playground_control_' + name + '.py'
        raw = (PREPARATION / filename).read_bytes(); (code / filename).write_bytes(raw)
        sources['uv-experiment/preparation/' + filename] = hashlib.sha256(raw).hexdigest()
    script = tmp_path / 'native-helper.py'; script.write_text(NATIVE_HELPER)
    runner = load('material_capacity_runner', PREPARATION / 'playground_control_runner.py')
    real = authority.guarded_popen
    children = []
    def spawn(command, fd, **kwargs):
        with pytest.raises(BlockingIOError), authority.RuntimeLock(paths.state_dir): pass
        child = real([sys.executable, '-I', '-B', str(script), str(PREPARATION), str(code), str(case.runtime)], fd, **kwargs)
        children.append(child); return child
    monkeypatch.setattr(authority, 'guarded_popen', spawn)
    payload = {'action': action, 'credential': {}, 'runtime_root': str(case.runtime), 'runtime_material': None, 'sources': sources}
    assert runner.credential_call(paths, producer, payload, provision=action == 'provision', original=original) == (
        {'provisioned': True} if action == 'provision' else {'revoked': True, 'unlinked': True, 'credential_created': False})
    assert children[0].poll() is not None
    assert (paths.state_dir / 'admission.json').read_bytes() == before
    verify_live_material(paths, original)


@pytest.mark.skipif(sys.platform != 'linux', reason='native Linux guardian subreaper and pipe backpressure')
@pytest.mark.parametrize('provision', [False, True])
@pytest.mark.parametrize('input_case', ['never-read', 'prefix-stall', 'prefix-exit'])
def test_credential_native_large_input_backpressure_retains_authority_until_reaped(tmp_path, monkeypatch, provision, input_case):
    import fcntl
    import time
    from docassemble_executor import authority
    from docassemble_executor.admission import Admission
    from test_credential_child_authority import proof_contender, wait_for
    state = tmp_path / 'state'
    admission = Admission(state)
    admission.open(consumers=True)
    if not provision: admission.close('cleanup remains closed')
    admission_before = admission.path.read_bytes()
    proof_path = tmp_path / 'proof.lock'; proof_path.touch(mode=0o600)
    ready, survivor_ready, release = [tmp_path / name for name in ('helper-ready', 'survivor-ready', 'release')]
    script = tmp_path / 'input-helper.py'
    script.write_text('''import os,sys,time
from pathlib import Path
root=Path(sys.argv[1]);case=sys.argv[2]
# Leave a detached, fd-closing descendant to prove guardian-only authority after
# the controller's bounded refusal and closure of its own lease descriptors.
if os.fork()==0:
 os.setsid();os.closerange(0,1024)
 (root/'survivor-ready').write_text(str(os.getpid()))
 while not (root/'release').exists():time.sleep(.01)
 os._exit(0)
count=0 if case=='never-read' else len(os.read(0,4096))
(root/'helper-ready').write_text(str(os.getpid())+':'+str(count))
if case=='prefix-exit':
 (root/'helper-exited').touch()
 raise SystemExit(1)
while not (root/'release').exists():time.sleep(.01)
''')
    runner = load('capacity_input_backpressure_runner', PREPARATION / 'playground_control_runner.py')
    assert runner.CREDENTIAL_SECONDS == 30
    diagnostics = load('capacity_input_backpressure_diagnostics', PREPARATION / 'playground_control_diagnostics.py')
    runner.DIAGNOSTICS = diagnostics
    key = 'NativeInputCredentialSecret12345'
    assert len(key) == 32
    material = {f'lib/python3.14/site-packages/fixture/{number:05d}.py': HASH for number in range(20000)}
    action = 'provision' if provision else 'revoke'
    payload = {'action': action, 'credential': {'test_secret': key}, 'sources': {}, 'runtime_material': material}
    material_size = len(canonical(material)); wire_size = len(credential_input(payload))
    assert MAX_BYTES < material_size < MAX_MATERIAL_BYTES
    assert credential_envelope_size(payload) < MAX_BYTES and MAX_BYTES < wire_size < MAX_CREDENTIAL_INPUT_BYTES
    children, input_fd, writes = [], [], []
    actual_spawn, actual_write = authority.guarded_popen, os.write
    def spawn(argv, fd, extra_fds=(), **kwargs):
        assert key not in ' '.join(argv) and not any(key in value for value in os.environ.values())
        assert kwargs['stderr'] is subprocess.DEVNULL and kwargs['close_fds'] is True
        child = actual_spawn([sys.executable, '-I', '-B', str(script), str(tmp_path), input_case], fd,
                             extra_fds=extra_fds, **kwargs)
        children.append(child); input_fd.append(child.stdin.fileno())
        wait_for(survivor_ready)
        with pytest.raises(BlockingIOError), authority.RuntimeLock(state): pass
        assert admission.drain(.05) is (not provision)
        assert proof_contender(proof_path) == 17
        return child
    def write(fd, raw):
        count = actual_write(fd, raw)
        if input_fd and fd == input_fd[0]: writes.append(count)
        return count
    monkeypatch.setattr(authority, 'guarded_popen', spawn)
    monkeypatch.setattr(runner.os, 'write', write)
    paths = SimpleNamespace(state_dir=state, runtime_venv=Path('/fixed/runtime'))
    start = time.monotonic()
    try:
        with proof_path.open('rb') as proof:
            fcntl.flock(proof, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(RuntimeError, match='credential cleanup process unavailable') as error:
                runner.credential_call(paths, producer, payload, provision=provision, proof_lock_fd=proof.fileno())
        elapsed = time.monotonic() - start
        assert 30 <= elapsed < 35
        assert key not in str(error.value) and key not in json.dumps(runner.FAILURE)
        assert runner.FAILURE == diagnostics.envelope(action, 'transport', 'timeout')
        assert 0 < sum(writes) < wire_size, 'large valid credential input must remain unsent'
        helper_pid, count = map(int, ready.read_text().split(':'))
        assert (count == 0) if input_case == 'never-read' else (0 < count <= 4096)
        assert (tmp_path / 'helper-exited').exists() is (input_case == 'prefix-exit')
        assert len(children) == 1 and children[0].poll() is None
        assert not Path('/proc/' + str(helper_pid)).exists()
        assert Path('/proc/' + survivor_ready.read_text()).exists()
        # Only the guardian still owns these descriptions here: credential_call
        # and the proof context have both exited, not merely reached spawn.
        with pytest.raises(BlockingIOError), authority.RuntimeLock(state): pass
        assert admission.drain(.05) is (not provision)
        assert proof_contender(proof_path) == 17
        assert admission.path.read_bytes() == admission_before
    finally:
        release.touch()
        for child in children: child.wait(timeout=5)
    assert not Path('/proc/' + str(children[0].pid)).exists()
    assert not Path('/proc/' + survivor_ready.read_text()).exists()
    with authority.RuntimeLock(state): pass
    assert admission.drain(.1) and proof_contender(proof_path) == 0
    assert admission.path.read_bytes() == admission_before
    (tmp_path / 'input-observations.json').write_text(json.dumps({
        'case': input_case, 'provision': provision, 'material_bytes': material_size,
        'envelope_bytes': credential_envelope_size(payload), 'wire_bytes': wire_size,
        'sent_bytes': sum(writes), 'helper_read_bytes': count, 'elapsed_seconds': elapsed,
        'guardian_retained_exclusion_after_refusal': True, 'guardian_and_descendant_reaped': True,
    }, sort_keys=True))


@pytest.mark.skipif(os.geteuid() != 0, reason='genuine root child pre-bootstrap stdin refusal')
@pytest.mark.parametrize('truncation', ['prefix', 'large-tail'])
def test_credential_child_native_truncated_stdin_rejects_before_bootstrap(tmp_path, truncation):
    script = tmp_path / 'truncated-child.py'
    script.write_text('''import importlib.machinery,importlib.util,sys
from pathlib import Path
prep,root=map(Path,sys.argv[1:])
importlib.machinery.SourceFileLoader.get_code=lambda loader,name:compile(Path(loader.get_filename(name)).read_bytes(),loader.get_filename(name),'exec',dont_inherit=True)
spec=importlib.util.spec_from_file_location('truncated_credentials',prep/'playground_control_credentials.py')
c=importlib.util.module_from_spec(spec);spec.loader.exec_module(c)
def forbidden(*args):
 (root/'bootstrap-or-loader-ran').touch()
 raise RuntimeError('bootstrap or loader unexpectedly executed')
c.checked=c.runtime_source_loaders=c.descriptor_config=c.configured_operation=forbidden
try:c.main()
except ValueError:
 assert c.DIAGNOSTICS is None and c.ACTION is None and c.STAGE=='source-loader'
 raise SystemExit(17)
raise SystemExit(18)
''')
    key = 'TruncatedNativeInputSecret1234567'
    payload = {'action': 'provision', 'credential': {'test_secret': key}, 'sources': {},
               'runtime_root': '/runtime', 'runtime_material': sized_material(MAX_BYTES + 1)}
    raw = credential_input(payload)
    assert len(raw) > MAX_BYTES
    child = subprocess.Popen([sys.executable, '-I', '-B', str(script), str(PREPARATION), str(tmp_path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # Actual pipe EOF within a JSON string or just before the final brace. The
    # large-tail case delivers >2MiB of actual child stdin, not partial stdout.
    truncated = raw[:4096] if truncation == 'prefix' else raw[:-1]
    if truncation == 'large-tail': assert len(truncated) > MAX_BYTES
    stdout, stderr = child.communicate(truncated, timeout=5)
    assert child.returncode == 17 and stdout == stderr == b''
    assert key.encode() not in stdout + stderr
    assert not (tmp_path / 'bootstrap-or-loader-ran').exists()
    assert not Path('/proc/' + str(child.pid)).exists()
    (tmp_path / 'truncated-input-observations.json').write_text(json.dumps({
        'case': truncation, 'complete_wire_bytes': len(raw), 'actual_stdin_bytes': len(truncated),
        'exit': child.returncode, 'stdout_bytes': len(stdout), 'stderr_bytes': len(stderr),
        'bootstrap_and_loader_ran': False,
    }, sort_keys=True))


def test_parent_oversize_rejects_before_spawn_and_encoding_uses_deadline(tmp_path, monkeypatch):
    from docassemble_executor import authority
    from docassemble_executor.admission import Admission
    Admission(tmp_path).close('cleanup')
    runner = load('oversize_capacity_runner', PREPARATION / 'playground_control_runner.py')
    spawned = []
    monkeypatch.setattr(authority, 'guarded_popen', lambda *a, **k: spawned.append(True))
    paths = SimpleNamespace(state_dir=tmp_path, runtime_venv=Path('/fixed/runtime'))
    payload = {'action': 'revoke', 'runtime_material': {}, 'padding': 'x' * MAX_BYTES}
    with pytest.raises(AssertionError): runner.credential_call(paths, producer, payload, provision=False)
    payload = {'action': 'revoke', 'runtime_material': {}}
    monkeypatch.setattr(runner, 'CREDENTIAL_SECONDS', 0)
    with pytest.raises(TimeoutError): runner.credential_call(paths, producer, payload, provision=False)
    assert not spawned


@pytest.mark.parametrize('case', ['wire', 'envelope', 'material', 'duplicate', 'noncanonical'])
def test_child_input_rejects_before_loader_or_config(monkeypatch, case):
    child = load('capacity_child_negative', PREPARATION / 'playground_control_credentials.py')
    monkeypatch.setattr(child.os, 'geteuid', lambda: 0)
    sources = {'uv-experiment/preparation/playground_control_handoff.py': HASH}
    payload = {'action': 'provision', 'sources': sources, 'runtime_root': '/runtime', 'runtime_material': {}}
    if case == 'wire': raw = b'x' * (MAX_CREDENTIAL_INPUT_BYTES + 1)
    elif case == 'envelope': raw = canonical(dict(payload, padding='x' * MAX_BYTES))
    elif case == 'material': raw = canonical(dict(payload, runtime_material=sized_material(MAX_MATERIAL_BYTES + 1)))
    elif case == 'duplicate': raw = canonical(payload).replace(b'"action":', b'"action":"provision","action":')
    else: raw = canonical(payload) + b'\n'
    monkeypatch.setattr(child.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(raw)))
    calls = []
    def checked(*args):
        calls.append('handoff'); return (PREPARATION / 'playground_control_handoff.py').read_bytes()
    monkeypatch.setattr(child, 'checked', checked)
    monkeypatch.setattr(child, 'runtime_source_loaders', lambda *a: calls.append('loader'))
    monkeypatch.setattr(child, 'descriptor_config', lambda *a: calls.append('config'))
    with pytest.raises((AssertionError, ValueError)): child.main()
    assert calls == (['handoff'] if case == 'material' else [])
    assert child.MAX_CREDENTIAL_INPUT_BYTES == MAX_CREDENTIAL_INPUT_BYTES


def test_generic_json_fixed_source_config_output_and_external_input_stay_small(tmp_path, monkeypatch):
    import playground_control_authority
    import playground_control_handoff
    child = load('capacity_small_bounds', PREPARATION / 'playground_control_credentials.py')
    runner = load('capacity_external_bound', PREPARATION / 'playground_control_runner.py')
    assert playground_control_authority.MAX_BYTES == playground_control_handoff.MAX_BYTES == child.MAX_BYTES == runner.MAX_BYTES == MAX_BYTES
    with pytest.raises(AssertionError): playground_control_authority.captured_json(b'{}' + b' ' * (MAX_BYTES - 1))
    file = tmp_path / 'source'; file.write_bytes(b'x' * (MAX_BYTES + 1))
    with pytest.raises(AssertionError): playground_control_handoff.read_source_bytes(file)
    monkeypatch.setattr(runner.os, 'geteuid', lambda: 0)
    monkeypatch.setattr(runner, 'source_loaders', lambda: None)
    monkeypatch.setattr(runner.sys, 'stdin', SimpleNamespace(buffer=io.BytesIO(b'x' * (MAX_BYTES + 1))))
    with pytest.raises(AssertionError): runner.main()
    if os.getuid() == 0:
        with pytest.raises(AssertionError): child.checked(file, hashlib.sha256(file.read_bytes()).hexdigest())
        monkeypatch.setenv('DA_CONFIG_FILE', str(file))
        with pytest.raises(AssertionError), child.descriptor_config(playground_control_handoff): pass


@pytest.mark.parametrize('action', ['provision', 'revoke', 'live'])
def test_material_failure_fixed_allowlist_ceiling_and_separate_sink(tmp_path, action):
    observation = MaterialObservation(action, 'live' if action == 'live' else 'runner')
    fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for role in observation.ROLES:
            for phase in ('before', 'after'): observation.observe(role, phase, os.fstat(fd))
        raw = observation.failure_bytes()
        assert len(raw) <= MAX_MATERIAL_DIAGNOSTIC_BYTES
        value = json.loads(raw)
        assert set(value) == {'version', 'action', 'role', 'subcheck', 'worker_uid', 'worker_gid', 'metadata', 'comparisons', 'sizes', 'limits'}
        observation.write_failure(fd)
        if os.geteuid() == 0:
            assert (tmp_path / ('material-' + action + '-failure.json')).read_bytes() == raw
        else: assert not list(tmp_path.iterdir())
        observation.metadata['material']['before']['SECRET'] = 'StageObservationSecret'
        with pytest.raises(AssertionError): observation.failure_bytes()
        # Sink failure is not an exception and cannot replace the refusal.
        observation.write_failure(fd)
    finally: os.close(fd)
    observation.write_failure(-1)


@pytest.mark.parametrize('role', ['manifest', 'inventory'])
def test_retained_nonmaterial_exact_limit(worker_bundle, role):
    # Manifest formatting is authenticated via its parsed identity; selected
    # inventory still retains its exact raw hash at the unchanged 2MiB limit.
    dummy_manifest = {'installed-material.json': hashlib.sha256(b'{}').hexdigest(),
                      'inventory.json': hashlib.sha256(b'{}').hexdigest()}
    directory, expected = worker_bundle(b'{}',
        inventory=b'{}' + b' ' * (MAX_BYTES - 2) if role == 'inventory' else b'{}',
        manifest_padding=MAX_BYTES - len(json.dumps(dummy_manifest, sort_keys=True).encode()) if role == 'manifest' else 0)
    verify_retained(directory, expected)
    assert retained_read(directory, expected, 'inventory.json')
    assert (directory / (role + '.json')).stat().st_size == MAX_BYTES


@pytest.mark.parametrize('mutation', ['hash', 'owner', 'descriptor', 'path'])
def test_retained_hash_owner_descriptor_and_path_binding_refusals(worker_bundle, monkeypatch, mutation):
    import playground_control_retained as retained
    directory, expected = worker_bundle(b'{}')
    actual_stat = retained.os.fstat
    actual_read = retained.os.read
    if mutation == 'hash':
        # Change bytes without changing manifest authority.
        (directory / 'installed-material.json').write_bytes(b'[]')
    elif mutation == 'owner':
        def stat(fd):
            info = actual_stat(fd)
            if os.readlink('/proc/self/fd/' + str(fd)).endswith('installed-material.json'):
                return SimpleNamespace(st_mode=info.st_mode, st_uid=0)
            return info
        monkeypatch.setattr(retained.os, 'fstat', stat)
    else:
        reads = []
        def read(fd, size):
            raw = actual_read(fd, size)
            if raw and not reads and os.readlink('/proc/self/fd/' + str(fd)).endswith('installed-material.json'):
                reads.append(True)
                path = directory / 'installed-material.json'
                if mutation == 'descriptor': path.write_bytes(b'[]')
                else:
                    path.rename(directory / 'old-material')
                    path.write_bytes(b'{}')
            return raw
        monkeypatch.setattr(retained.os, 'read', read)
    with pytest.raises(AssertionError): retained_read(directory, expected, 'installed-material.json')


@pytest.mark.skipif(os.geteuid() != 0, reason='actual root bootstrap and private material failure record')
def test_live_material_failure_uses_authenticated_sink_and_same_descriptor(worker_bundle, tmp_path, monkeypatch):
    import playground_control_live as live
    directory, expected = worker_bundle(b'{}' + b' ' * (MAX_MATERIAL_BYTES - 1))
    # Full hashing succeeds; the same selected descriptor exposes the overlimit.
    verify_retained(directory, expected)
    monkeypatch.setenv('DA_DURABLE_WORK_STORE', str(directory.parent))
    original = {'published_bundle': {'digest': directory.name, 'inventory': {}}, 'receipt': {'inventory': {}}}
    # Manifest identity remains the original value; only the bundle pathname in
    # this disposable fixture is synthetic, not a replacement authority.
    real_verify = live.verify_retained
    monkeypatch.setattr(live, 'verify_retained', lambda path, value: real_verify(path, expected))
    real_read = live.retained_read
    monkeypatch.setattr(live, 'retained_read', lambda path, value, name, obs: real_read(path, expected, name, obs))
    private = tmp_path / 'private'; private.mkdir(mode=0o700)
    fd = os.open(private, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(AssertionError): live.verify_live_material(SimpleNamespace(), original, handoff=SimpleNamespace(directory=fd))
    finally: os.close(fd)
    value = json.loads((private / 'material-live-failure.json').read_bytes())
    assert value['subcheck'] == 'file-size'
    assert value['metadata']['material']['before']['size'] == MAX_MATERIAL_BYTES + 1
    assert value['worker_uid'] != 0
    assert 'bundle' not in json.dumps(value['sizes'])


@pytest.mark.skipif(os.geteuid() != 0, reason='actual authenticated root helper source bootstrap')
def test_credential_native_nearcap_wire_with_independent_components(tmp_path, monkeypatch):
    from docassemble_executor import authority
    from docassemble_executor.admission import Admission
    code = tmp_path / 'code'; code.mkdir()
    sources = {}
    for name in ('handoff', 'diagnostics'):
        filename = 'playground_control_' + name + '.py'
        raw = (PREPARATION / filename).read_bytes(); (code / filename).write_bytes(raw)
        sources['uv-experiment/preparation/' + filename] = hashlib.sha256(raw).hexdigest()
    script = tmp_path / 'nearcap.py'
    script.write_text('''import importlib.machinery,importlib.util,sys
from contextlib import contextmanager
from pathlib import Path
prep,code=map(Path,sys.argv[1:])
importlib.machinery.SourceFileLoader.get_code=lambda loader,name:compile(Path(loader.get_filename(name)).read_bytes(),loader.get_filename(name),'exec',dont_inherit=True)
spec=importlib.util.spec_from_file_location('nearcap_credentials',prep/'playground_control_credentials.py')
c=importlib.util.module_from_spec(spec);spec.loader.exec_module(c);c.CODE=code
@contextmanager
def config(h):yield
c.descriptor_config=config
original=c.runtime_source_loaders
installed=[]
def loader(root,material):
    assert len(c.canonical(material))==8*1024*1024
    installed.append(True);return original(root,material)
c.runtime_source_loaders=loader
def operation(payload,h,sources,origins):
    assert installed==[True] and h.credential_envelope_size(payload)==2*1024*1024
    return {'revoked':True,'unlinked':True,'credential_created':False}
c.configured_operation=operation
raise SystemExit(c.entrypoint())
''')
    paths = SimpleNamespace(state_dir=tmp_path / 'state', runtime_venv=Path(sys.prefix))
    Admission(paths.state_dir).close('cleanup capacity fixture')
    runner = load('capacity_nearcap_runner', PREPARATION / 'playground_control_runner.py')
    real = authority.guarded_popen
    monkeypatch.setattr(authority, 'guarded_popen', lambda command, fd, **kwargs:
        real([sys.executable, '-I', '-B', str(script), str(PREPARATION), str(code)], fd, **kwargs))
    payload = {'action': 'revoke', 'sources': sources, 'credential': {}, 'runtime_root': sys.prefix,
               'runtime_material': sized_material(MAX_MATERIAL_BYTES), 'padding': ''}
    payload['padding'] = 'x' * (MAX_BYTES - credential_envelope_size(payload))
    assert len(credential_input(payload)) == MAX_CREDENTIAL_INPUT_BYTES - 4
    # Parser/pipe capacity only: no synthetic pathname map is presented as an
    # accepted filesystem/runtime authority. The real producer case above does.
    import time
    start = time.monotonic()
    assert runner.credential_call(paths, producer, payload, provision=False) == {'revoked': True, 'unlinked': True, 'credential_created': False}
    assert time.monotonic() - start < 30
