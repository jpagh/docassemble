"""Generated fixed packaging declarations and native loaders, not real image proof."""
import ast
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib

import pytest

from playground_overlay_fixture import ROOT, load
from image_construction_fixture import construction_script
from docassemble_executor import resumption_sources as sources


def test_generated_manifest_declares_exact_installed_source_bytes(tmp_path):
    generator = load('slice4_package_generator', ROOT / 'uv-experiment/fixture/package_control_resumption.py')
    executor, shared, code = [tmp_path / name for name in ('executor', 'shared', 'fixed')]
    executor.mkdir(); shared.mkdir(); code.mkdir()
    for name in sources.SOURCE_PATHS:
        if name.startswith(('uv-experiment/executor/', 'uv-experiment/fixture/executor/')):
            (executor / Path(name).name).write_bytes((ROOT/name).read_bytes())
        elif name.startswith('docassemble_base/'):
            (shared / Path(name).name).write_bytes((ROOT/name).read_bytes())
    manifest = generator.package(ROOT, code, executor, shared, sources.SOURCE_PATHS, sources.PYTHON)
    declared = json.loads((code/'build-sources.json').read_bytes())
    assert set(declared) == {'format','producer_sources','python'}
    assert declared['python'] == '/usr/share/docassemble/executor-venv/bin/python'
    assert set(manifest) == set(sources.SOURCE_PATHS)
    assert (code/'build-sources.json').stat().st_mode & 0o777 == 0o600
    for name in sources.SOURCE_PATHS:
        installed = sources.fixed_path(name,executor,shared,code)
        assert installed.read_bytes() == (ROOT/name).read_bytes()
        assert hashlib.sha256(installed.read_bytes()).hexdigest() == manifest[name]
    assert 'tests' not in declared and 'passed' not in declared
    (executor/'controller.py').write_bytes(b'stale controller')
    with pytest.raises(AssertionError,match='installed firstparty source mismatch'):
        generator.package(ROOT,code,executor,shared,sources.SOURCE_PATHS,sources.PYTHON)


def test_image_build_executor_sync_copies_sources_without_changing_runtime_sync_policy():
    build = construction_script()
    syncs = [shlex.split(line) for line in build.splitlines() if ' uv sync ' in line]
    assert syncs == [
        ['UV_PROJECT_ENVIRONMENT=$EXECUTOR_VENV', 'uv', 'sync', '--frozen',
         '--link-mode', 'copy', '--project', '/opt/docassemble-executor'],
        ['UV_PROJECT_ENVIRONMENT=$RUNTIME_VENV', 'uv', 'sync', '--frozen',
         '--project', '$BUNDLE_ROOT/core-r1'],
        ['UV_PROJECT_ENVIRONMENT=$RUNTIME_VENV', 'uv', 'sync', '--frozen',
         '--no-build', '--project', '$BUNDLE_ROOT/$name'],
    ]
    assert 'UV_LINK_MODE' not in build
    assert build.index(' uv sync ') < build.index('"$FIXTURE/package_control_resumption.py"')


def image_build_fixed_source_hardening():
    build = construction_script()
    sync = 'UV_PROJECT_ENVIRONMENT="$EXECUTOR_VENV" uv sync --frozen --link-mode copy --project /opt/docassemble-executor'
    before_package = build.split(sync, 1)[1].split('"$FIXTURE/package_control_resumption.py"', 1)[0]
    return [shlex.split(line) for line in before_package.splitlines()
            if line.startswith(('chown -R ', 'chmod -R '))]


def test_image_build_hardens_fixed_sources_after_sync_before_packaging():
    assert image_build_fixed_source_hardening() == [
        ['chown', '-R', 'root:root', '/opt/docassemble-executor', '/docassemble_base', '$EXECUTOR_VENV'],
        ['chmod', '-R', 'go-w', '/opt/docassemble-executor', '/docassemble_base', '$EXECUTOR_VENV'],
    ]
    # The actual editable origin, source shared namespace and installed shared
    # namespace are covered, not mutable runtime/cache or all of /opt.
    docker = (ROOT / 'uv-experiment/fixture/Dockerfile').read_text()
    assert 'USER root' in docker and 'COPY uv-experiment/executor /opt/docassemble-executor' in docker
    assert 'COPY docassemble_base/docassemble/base/managed_json.py /docassemble_base/docassemble/base/managed_json.py' in docker


@pytest.mark.skipif(os.geteuid() != 0, reason='full fixed-source checker requires root-owned native layout')
def test_copied_group_writable_firstparty_sources_package_after_image_build_hardening(tmp_path):
    source_root = tmp_path / 'proof-sources'
    executor_root = source_root / 'uv-experiment/executor'
    shared_source_root = source_root / 'docassemble_base'
    executor_venv = tmp_path / 'executor-venv'
    installed_shared = executor_venv / 'lib/python3.14/site-packages/docassemble/base'
    code = tmp_path / 'fixed'
    code.mkdir()
    for name in sources.SOURCE_PATHS:
        copied = source_root / name
        copied.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / name, copied)
        copied.chmod(0o664)
        if name.startswith('uv-experiment/fixture/executor/'):
            merged = executor_root / 'src/docassemble_executor' / Path(name).name
            merged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(copied, merged)
            merged.chmod(0o664)
        if name.startswith('docassemble_base/'):
            installed = installed_shared / Path(name).name
            installed.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(copied, installed)
    tool = executor_venv / 'bin/tool'
    tool.parent.mkdir(parents=True)
    tool.write_bytes(b'#!/bin/sh\nexit 0\n')
    tool.chmod(0o775)
    for directory in (executor_root, shared_source_root, executor_venv, tool.parent):
        directory.chmod(0o775)
    mutable = tmp_path / 'runtime-cache'
    mutable.mkdir(mode=0o775)
    sentinel = mutable / 'untouched'
    sentinel.write_bytes(b'mutable sentinel')
    sentinel.chmod(0o664)
    untouched = [(path.stat().st_uid, path.stat().st_gid, path.stat().st_mode) for path in (mutable, sentinel)]

    # Fresh interpreter loads the copied executor and installed shared modules.
    # Only fixed-root relocation is synthetic; package, trust reader, complete
    # inventory/hash checks and loaded-source verification all run unmodified.
    driver = '''import runpy, sys
from pathlib import Path
source_root, venv, code, generator, phase = sys.argv[1:]
source_root, venv, code = map(Path, (source_root, venv, code))
executor = source_root / 'uv-experiment/executor/src/docassemble_executor'
shared = venv / 'lib/python3.14/site-packages/docassemble/base'
sys.path[:0] = [str(executor.parent), str(shared.parents[1])]
from docassemble_executor import resumption_capture as producer
assert producer.EXECUTOR_CODE == executor and producer.SHARED_CODE == shared
producer.CODE = code
package = runpy.run_path(generator)['package']
mapping = package(source_root, code, executor, shared, producer.SOURCE_PATHS, producer.PYTHON)
if phase == 'before':
    for path in (executor / '_private_build_backend.py', shared / 'managed_adoption.py'):
        try:
            producer.trusted_bytes(path)
        except AssertionError as refused:
            assert 'trusted source permissions refused' in str(refused)
            assert 'mode=0o664 private=False' in str(refused)
        else:
            raise AssertionError('group-writable firstparty source accepted')
    try:
        producer.checked_fixed_sources({'producer_sources': mapping})
    except AssertionError as refused:
        assert 'trusted source permissions refused' in str(refused)
    else:
        raise AssertionError('unprotected fixed inventory accepted')
else:
    fixed = producer.checked_fixed_sources({'producer_sources': mapping})
    assert set(fixed) == {Path(name).name for name in producer.SOURCE_PATHS if name.startswith('uv-experiment/preparation/')}
print(phase + ': real native packaging/full checker')
'''
    arguments = [str(source_root), str(executor_venv), str(code), str(ROOT / 'uv-experiment/fixture/package_control_resumption.py')]
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    before = subprocess.run([sys.executable, '-I', '-B', '-c', driver, *arguments, 'before'],
                            capture_output=True, text=True, env=env, timeout=20)
    assert before.returncode == 0, before.stderr
    roots = {'/opt/docassemble-executor': str(executor_root), '/docassemble_base': str(shared_source_root),
             '$EXECUTOR_VENV': str(executor_venv)}
    commands = image_build_fixed_source_hardening()
    assert len(commands) == 2
    for command in commands:
        assert command[:3] in (['chown', '-R', 'root:root'], ['chmod', '-R', 'go-w'])
        assert command[3:] == list(roots), 'never run hardening against native host paths'
        subprocess.run([*command[:3], *(roots[token] for token in command[3:])], check=True, env=env, timeout=20)
    for root in (executor_root, shared_source_root, executor_venv):
        for path in (root, *root.rglob('*')):
            info = path.stat()
            assert info.st_uid == 0 and info.st_gid == 0 and not info.st_mode & 0o022
    assert tool.stat().st_mode & 0o777 == 0o755
    assert tool.parent.stat().st_mode & 0o777 == 0o755
    assert untouched == [(path.stat().st_uid, path.stat().st_gid, path.stat().st_mode) for path in (mutable, sentinel)]
    after = subprocess.run([sys.executable, '-I', '-B', '-c', driver, *arguments, 'after'],
                           capture_output=True, text=True, env=env, timeout=20)
    assert after.returncode == 0, after.stderr
    assert after.stdout == 'after: real native packaging/full checker\n'


@pytest.mark.skipif(os.geteuid() != 0, reason='real trusted_bytes requires root-owned fixed sources')
def test_trusted_bytes_refuses_linked_installed_managed_adoption_and_accepts_independent_copy(tmp_path):
    from docassemble_executor import resumption_capture as producer

    name = 'docassemble_base/docassemble/base/managed_adoption.py'
    raw = (producer.SHARED_CODE / Path(name).name).read_bytes()
    assert raw == (ROOT / name).read_bytes()
    cache = tmp_path / 'uv-cache'
    shared = tmp_path / 'site-packages/docassemble/base'
    copied_shared = tmp_path / 'copied-site-packages/docassemble/base'
    for directory in (cache, shared, copied_shared):
        directory.mkdir(parents=True)
    cached = cache / Path(name).name
    cached.write_bytes(raw)
    cached.chmod(0o644)
    linked = sources.fixed_path(name, tmp_path / 'executor', shared, tmp_path / 'fixed')
    os.link(cached, linked)
    copied = sources.fixed_path(name, tmp_path / 'executor', copied_shared, tmp_path / 'fixed')
    shutil.copyfile(linked, copied)
    copied.chmod(0o644)

    # Real installed shared bytes in a root-owned native layout, not image proof.
    # No ownership/metadata doubles: both calls execute the complete reader.
    for path, links in ((linked, 2), (copied, 1)):
        info = path.stat()
        assert stat.S_ISREG(info.st_mode) and info.st_uid == 0
        assert info.st_nlink == links and info.st_size <= producer.MAX_BYTES
        assert not info.st_mode & 0o022
        parent = path.parent.stat()
        assert parent.st_uid == 0 and not parent.st_mode & 0o022
        assert hashlib.sha256(path.read_bytes()).hexdigest() == hashlib.sha256(raw).hexdigest()
    assert not os.path.samefile(linked, copied)
    with pytest.raises(AssertionError, match='trusted source metadata refused') as refused:
        producer.trusted_bytes(linked)
    assert f'path={linked}' in str(refused.value) and 'nlink=2' in str(refused.value)
    assert producer.trusted_bytes(copied) == raw
    assert os.path.samefile(cached, linked) and linked.stat().st_nlink == 2


def test_fixed_inventory_closes_existing_executor_shared_and_preparation_dependencies():
    inventory=set(sources.SOURCE_PATHS)
    executor=ROOT/'uv-experiment/executor/src/docassemble_executor'
    assert {str(path.relative_to(ROOT)) for path in executor.glob('*.py')} <= inventory
    fixture = ROOT/'uv-experiment/fixture/executor/docassemble_executor'
    assert {str(path.relative_to(ROOT)) for path in fixture.glob('*.py')} <= inventory
    project=tomllib.loads((ROOT/'uv-experiment/executor/pyproject.toml').read_text())
    shared=project['tool']['hatch']['build']['targets']['wheel']['force-include']
    assert {str((ROOT/'uv-experiment/executor'/name).resolve().relative_to(ROOT)) for name in shared} <= inventory
    # Direct proof/runner prep imports are source-bound without baking the proof
    # workflow into PID1. Runtime scripts use the existing installed image contract.
    prep=ROOT/'uv-experiment/preparation'
    for module in ('playground_control_collector','playground_control_runner','playground_control_resumption','playground_control_authority','playground_control_credentials'):
        path=prep/(module+'.py')
        for node in ast.walk(ast.parse(path.read_bytes())):
            if isinstance(node,ast.ImportFrom) and node.module and (prep/(node.module+'.py')).exists():
                assert str((prep/(node.module+'.py')).relative_to(ROOT)) in inventory
    docker=(ROOT/'uv-experiment/fixture/Dockerfile').read_text()
    for name in inventory:
        if name.startswith('uv-experiment/preparation/'):
            assert name in docker, 'fixed preparation source not staged by Dockerfile'
    build=(ROOT/'uv-experiment/fixture/image-build.sh').read_text()
    assert 'package_control_resumption.py' in build
    assert '/opt/docassemble/tooling' not in docker+build
    assert not any('site-packages' in name or '__pycache__' in name or '/tests/' in name for name in inventory)


@pytest.mark.parametrize('failure', [None,'hash','stale-code','origin','loader'])
def test_native_loaded_origin_and_stale_source_refusal(tmp_path, monkeypatch, failure):
    path=tmp_path/'native_source.py';path.write_text('def observed():\n    return 1\n')
    module=load('slice4_native_source',path)
    raw=path.read_bytes()
    if failure=='hash':raw=b'changed source'
    if failure=='stale-code':
        path.write_text('def observed():\n    return 2\n');raw=path.read_bytes()
    if failure=='origin':module.__spec__.origin='/wrong/origin.py'
    if failure=='loader':module.__spec__.loader=object()
    mapping={'source':hashlib.sha256(raw).hexdigest()}
    if failure is None:sources.verify_loaded_sources(mapping,{'source':path})
    else:
        with pytest.raises(AssertionError):sources.verify_loaded_sources(mapping,{'source':path})
    monkeypatch.delitem(sys.modules,'slice4_native_source')


def test_fixed_runtime_imports_are_retained_material_bound_before_execution(tmp_path, monkeypatch):
    helper=load('slice4_credential_origin',ROOT/'uv-experiment/preparation/playground_control_credentials.py')
    monkeypatch.setattr(sys,'prefix',str(tmp_path))
    path=tmp_path/'lib/module.py';path.parent.mkdir();path.write_text('value = 1\n')
    material={'lib/module.py':hashlib.sha256(path.read_bytes()).hexdigest()}
    from importlib.machinery import SourceFileLoader
    original=SourceFileLoader.get_code
    monkeypatch.setattr(SourceFileLoader,'get_code',original)
    origins=helper.runtime_source_loaders(str(tmp_path),material)
    loader=SourceFileLoader('docassemble.test_module',str(path))
    code=loader.get_code('docassemble.test_module')
    assert code.co_filename==str(path) and origins['docassemble.test_module']['sha256']==material['lib/module.py']
    path.write_text('value = 2\n')
    with pytest.raises(AssertionError,match='source mismatch'):loader.get_code('docassemble.test_module')
    outside=tmp_path.parent/'outside-runtime.py';outside.write_text('value = 1\n')
    with pytest.raises(AssertionError,match='origin mismatch'):
        SourceFileLoader('docassemble.other',str(outside)).get_code('docassemble.other')
    SourceFileLoader.get_code=original


def test_api_allowlist_refuses_signature_or_decorator_drift():
    helper=load('slice4_api_allowlist',ROOT/'uv-experiment/preparation/playground_control_credentials.py')
    raw=(ROOT/helper.API).read_bytes();crypto=(ROOT/helper.CRYPTO).read_bytes()
    namespace={'serialized_api_key_writer':lambda function:function}
    for mutated in (raw.replace(b'def add_api_key(user_id, name, method, allowed, permissions=None):',b'def add_api_key(user_id, name, method, allowed, permissions=None, extra=None):'),
                    raw.replace(b'@serialized_api_key_writer\ndef delete_api_key',b'def delete_api_key')):
        with pytest.raises(AssertionError):helper.api_functions(mutated,crypto,dict(namespace))


@pytest.mark.parametrize('failure',[None,'missing','symlink','replacement'])
def test_genuine_descriptor_config_load_no_create_and_same_relative_semantics(tmp_path,monkeypatch,failure):
    import builtins
    import copy
    from types import SimpleNamespace
    helper=load('slice4_descriptor_config',ROOT/'uv-experiment/preparation/playground_control_credentials.py')
    h=load('slice4_descriptor_handoff',ROOT/'uv-experiment/preparation/playground_control_handoff.py')
    # Only optional HTTP/cloud and installed-distribution lookup are external
    # dependencies; the entire genuine loader executes unmodified source.
    monkeypatch.setitem(sys.modules,'httplib2',SimpleNamespace())
    import importlib.metadata
    version=importlib.metadata.version
    monkeypatch.setattr(importlib.metadata,'version',lambda name:'1.0' if name=='docassemble.base' else version(name))
    module=load('slice4_genuine_config',ROOT/'docassemble_base/docassemble/base/config.py')
    import docassemble.base
    monkeypatch.setattr(docassemble.base,'config',module,raising=False)
    monkeypatch.setitem(sys.modules,'docassemble.base.config',module)
    path=tmp_path/'actual.yml'
    if failure!='missing':
        path.write_text('secretkey: fixture-secret\nmodules: ./relative/modules\ndefault interview: relative/interview.yml\ndb:\n  name: original\n  password: escaped@password\n  ssl root cert: relative/ca.pem\n')
    if failure=='symlink':
        real=tmp_path/'target';path.rename(real);path.symlink_to(real)
    monkeypatch.setenv('DA_CONFIG_FILE',str(path))
    original_open=builtins.open
    opens=[]
    def read_only(file,mode='r',*args,**kwargs):
        assert not any(char in mode for char in 'wa+'), 'genuine loader attempted a write'
        opens.append(str(file));return original_open(file,mode,*args,**kwargs)
    monkeypatch.setattr(builtins,'open',read_only)
    if failure in ('missing','symlink'):
        with pytest.raises(OSError):
            with helper.descriptor_config(h):pass
        assert not opens
        assert not path.exists() if failure=='missing' else path.is_symlink()
    else:
        module.load(filename=str(path));original=copy.deepcopy(module.daconfig)
        expected=path.read_bytes()
        if failure=='replacement':
            with pytest.raises(AssertionError):
                with helper.descriptor_config(h) as config:
                    assert config==original
                    replacement=tmp_path/'replacement';replacement.write_bytes(expected);replacement.replace(path)
        else:
            with helper.descriptor_config(h) as config:
                assert config==original
                assert config['modules']=='./relative/modules' and config['db']['ssl root cert']=='relative/ca.pem'
            assert path.read_bytes()==expected
        assert any(value.startswith('/proc/self/fd/') for value in opens)


def test_native_host_runner_import_is_stdlib_only_without_product_packages(tmp_path):
    import subprocess
    script=ROOT/'uv-experiment/run-playground-install-proof.py'
    code='''import sys,runpy,importlib.abc
class RefuseProduct(importlib.abc.MetaPathFinder):
    def find_spec(self,name,*args):
        if name.startswith(('docassemble','sqlalchemy')): raise ImportError('product unavailable on host')
sys.meta_path.insert(0,RefuseProduct())
sys.path.insert(0,%r)
runpy.run_path(%r,run_name='source_host_only')
assert not any(n.startswith(('docassemble_executor','sqlalchemy')) for n in sys.modules)
print('stdlib-only host source import')
'''%(str(script.parent),str(script))
    result=subprocess.run([sys.executable,'-I','-B','-c',code],capture_output=True,text=True,timeout=10)
    assert result.returncode==0,result.stderr
    assert result.stdout=='stdlib-only host source import\n'


def test_source_inventory_reads_only_literal_data_never_repository_code(tmp_path):
    h=load('slice4_data_inventory',ROOT/'uv-experiment/preparation/playground_control_handoff.py')
    prep=tmp_path/'uv-experiment/preparation';prep.mkdir(parents=True)
    path=prep.parent/'fixture/executor/docassemble_executor/resumption_sources.py';path.parent.mkdir(parents=True)
    path.write_text("PYTHON='/usr/share/docassemble/executor-venv/bin/python'\nCODE=Path('/opt/docassemble-control-resumption')\nSOURCE_PATHS=('fixed.py',)\nraise RuntimeError('mounted code must never execute')\n")
    declared=h.source_inventory(prep)
    assert declared.SOURCE_PATHS==('fixed.py',)
    path.write_text("PYTHON=__import__('os').getcwd()\nCODE=Path('/opt/docassemble-control-resumption')\nSOURCE_PATHS=('fixed.py',)\n")
    with pytest.raises(ValueError):h.source_inventory(prep)


@pytest.mark.parametrize('failure',[None,'substring','extra','other-command','interpreter','kernel-executable'])
def test_actual_native_shebang_console_argv_grammar(tmp_path,monkeypatch,failure):
    import subprocess
    python=tmp_path/'bin/python';python.parent.mkdir();python.symlink_to(Path(sys.executable).resolve())
    console=python.with_name('da-executor')
    console.write_text('#!'+str(python)+'\nimport os,json\nfrom pathlib import Path\nprint(json.dumps({"command":[item.decode() for item in Path("/proc/self/cmdline").read_bytes().rstrip(b"\\0").split(b"\\0")],"executable":os.readlink("/proc/self/exe")}))\n')
    console.chmod(0o755)
    result=subprocess.run([str(console),'boot'],capture_output=True,text=True,timeout=5)
    assert result.returncode==0,result.stderr
    actual=json.loads(result.stdout)
    assert actual['command']==[str(python),str(console),'boot']
    command=[item.encode() for item in actual['command']];exe=actual['executable']
    monkeypatch.setattr(sources,'PYTHON',str(python))
    if failure=='substring':command[1]=b'/tmp/docassemble-executor-spoof.py'
    if failure=='extra':command.append(b'--force')
    if failure=='other-command':command[2]=b'apply-runtime'
    if failure=='interpreter':command[0]=b'/unavailable/python'
    if failure=='kernel-executable':exe='/unavailable/python'
    if failure is None:sources.validate_boot_command(command,exe)
    else:
        with pytest.raises(AssertionError):sources.validate_boot_command(command,exe)


def test_fixed_helper_proc_reader_observes_native_console_incarnation(tmp_path,monkeypatch):
    import os
    import select
    import subprocess
    if os.geteuid()!=0:pytest.skip('native root /proc identity source composition')
    helper=load('slice4_native_proc_helper',ROOT/'uv-experiment/preparation/playground_control_runner.py')
    python=tmp_path/'bin/python';python.parent.mkdir();python.symlink_to(Path(sys.executable).resolve())
    console=python.with_name('da-executor');console.write_text('#!'+str(python)+'\nimport time\nprint("ready",flush=True)\ntime.sleep(20)\n');console.chmod(0o755)
    child=subprocess.Popen([str(console),'boot'],stdout=subprocess.PIPE,text=True)
    try:
        assert select.select([child.stdout],[],[],5)[0] and child.stdout.readline()=='ready\n'
        real_stat,real_link=os.stat,os.readlink
        real_text,real_bytes=Path.read_text,Path.read_bytes
        def mapped(path):
            value=str(path)
            return value.replace('/proc/1/','/proc/'+str(child.pid)+'/',1) if value.startswith('/proc/1/') else value
        expected_ns=real_stat('/proc/'+str(child.pid)+'/ns/pid')
        expected_tick=real_text(Path('/proc/'+str(child.pid)+'/stat')).rsplit(')',1)[-1].split()[19]
        monkeypatch.setattr(Path,'read_text',lambda path,*args,**kwargs:real_text(Path(mapped(path)),*args,**kwargs))
        monkeypatch.setattr(Path,'read_bytes',lambda path:real_bytes(Path(mapped(path))))
        monkeypatch.setattr(os,'stat',lambda path,*args,**kwargs:real_stat(mapped(path),*args,**kwargs))
        monkeypatch.setattr(os,'readlink',lambda path,*args,**kwargs:real_link(mapped(path),*args,**kwargs))
        monkeypatch.setattr(sources,'PYTHON',str(python))
        # External /proc/PID1 boundary maps to a live real root console process.
        # This is native reader composition, not actual container PID1 evidence.
        observed=helper.current_boot()
        assert observed['pid_namespace']=={'device':expected_ns.st_dev,'inode':expected_ns.st_ino}
        assert observed['pid1_start_tick']==expected_tick
        assert observed['executable']==str(Path(sys.executable).resolve()) and observed['euid']==0
    finally:
        child.terminate();child.wait(timeout=5);child.stdout.close()


def test_boot_cmdline_framing_preserves_extra_empty_argument():
    raw=sources.PYTHON.encode()+b'\0'+str(Path(sources.PYTHON).with_name('da-executor')).encode()+b'\0boot\0\0'
    command=sources.decode_boot_command(raw)
    assert command[-1]==b'' and len(command)==4
    with pytest.raises(AssertionError):sources.validate_boot_command(command,str(Path(sources.PYTHON).resolve()))
    with pytest.raises(AssertionError):sources.decode_boot_command(raw[:-2])


def test_real_loaded_controller_dataclasses_properties_and_contextmanager_sources():
    from docassemble_executor import controller, admission
    modules=[module for name,module in tuple(sys.modules.items()) if name.startswith(('docassemble_executor','docassemble.base.managed_')) and getattr(module,'__file__',None)]
    inventory={module.__name__:hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest() for module in modules}
    paths={module.__name__:Path(module.__file__) for module in modules}
    sources.verify_loaded_sources(inventory,paths)
    assert controller.Context.__dataclass_fields__ and isinstance(controller.Context.identity,property)
    assert hasattr(admission.Admission.lease,'__wrapped__')


@pytest.mark.parametrize('mutation',[None,'synthetic-spoof','synthetic-globals','generated-closure','stdlib-wrapper-globals','stale-property','stale-method'])
def test_native_source_declared_dataclass_regeneration_and_spoof_refusal(tmp_path,monkeypatch,mutation):
    import types
    path=tmp_path/'native_dataclass.py'
    raw='from dataclasses import dataclass, field\n@dataclass\nclass Data:\n    value: int = 1\n    items: list = field(default_factory=list)\n    @property\n    def current(self):\n        return self.value\n    def method(self):\n        return 7\n'
    path.write_text(raw);module=load('slice4_native_dataclass',path)
    if mutation=='synthetic-spoof':
        namespace={};exec('def __init__(self, value=1):\n    self.value=99\n',namespace)
        fake=namespace['__init__'];fake.__qualname__=module.Data.__init__.__qualname__;fake.__module__=module.__name__
        module.Data.__init__=fake
    elif mutation=='synthetic-globals':
        original=module.Data.__eq__
        module.Data.__eq__=types.FunctionType(original.__code__,{},original.__name__,original.__defaults__,original.__closure__)
    elif mutation=='generated-closure':
        original=module.Data.__init__
        cells=list(original.__closure__);cells[next(index for index,cell in enumerate(cells) if cell.cell_contents is list)]=types.CellType(lambda:[])
        module.Data.__init__=types.FunctionType(original.__code__,original.__globals__,original.__name__,original.__defaults__,tuple(cells))
    elif mutation=='stdlib-wrapper-globals':
        original=module.Data.__repr__
        module.Data.__repr__=types.FunctionType(original.__code__,{},original.__name__,original.__defaults__,original.__closure__)
    elif mutation=='stale-property':path.write_text(raw.replace('return self.value','return self.value + 1'))
    elif mutation=='stale-method':path.write_text(raw.replace('return 7','return 8'))
    inventory={'native':hashlib.sha256(path.read_bytes()).hexdigest()}
    if mutation is None:sources.verify_loaded_sources(inventory,{'native':path})
    else:
        with pytest.raises(AssertionError):sources.verify_loaded_sources(inventory,{'native':path})
    monkeypatch.delitem(sys.modules,module.__name__)


@pytest.mark.parametrize('mutation',[None,'hook-spoof','base-binding'])
def test_source_literal_protocol_reproduction_requires_real_hook_and_base(tmp_path,monkeypatch,mutation):
    import types
    path=tmp_path/'native_protocol.py'
    path.write_text('from typing import Protocol\nclass Builder(Protocol):\n    def build(self): ...\n')
    module=load('slice4_native_protocol',path)
    if mutation=='hook-spoof':
        original=vars(module.Builder)['__subclasshook__'].__func__
        fake=(lambda cls,other:True).__code__.replace(co_filename=original.__code__.co_filename,co_qualname=original.__code__.co_qualname)
        module.Builder.__subclasshook__=classmethod(types.FunctionType(fake,original.__globals__))
    elif mutation=='base-binding':module.Protocol=object
    inventory={'native':hashlib.sha256(path.read_bytes()).hexdigest()}
    if mutation is None:sources.verify_loaded_sources(inventory,{'native':path})
    else:
        with pytest.raises(AssertionError):sources.verify_loaded_sources(inventory,{'native':path})
    monkeypatch.delitem(sys.modules,module.__name__)


def test_loaded_nested_constant_code_origin_is_not_ignored(tmp_path,monkeypatch):
    import types
    path=tmp_path/'nested.py';path.write_text('def factory():\n    def callback():\n        return 7\n    return callback\n')
    module=load('slice4_nested_origin',path)
    code=module.factory.__code__;constants=tuple(value.replace(co_filename='/foreign.py') if isinstance(value,types.CodeType) else value for value in code.co_consts)
    module.factory.__code__=code.replace(co_consts=constants)
    with pytest.raises(AssertionError):sources.verify_loaded_sources({'native':hashlib.sha256(path.read_bytes()).hexdigest()},{'native':path})
    monkeypatch.delitem(sys.modules,module.__name__)


@pytest.mark.parametrize('replacement', ['foreign-before-class', 'missing', 'nonfunction', 'spoofed-metadata', 'staticmethod', 'default-binding'])
def test_dataclass_funcbuilder_actual_producer_binding_refused_before_regeneration(tmp_path, monkeypatch, replacement):
    import dataclasses
    original = dataclasses._FuncBuilder.add_fn
    calls = []
    def foreign(self, name, args, body, **kwargs):
        calls.append(name)
        if name == '__eq__': body = ['  return False']
        return original(self, name, args, body, **kwargs)
    path = tmp_path / 'producer_bound_dataclass.py'
    path.write_text('from dataclasses import dataclass\n@dataclass\nclass Data:\n    value: int\n')
    if replacement == 'foreign-before-class':
        monkeypatch.setattr(dataclasses._FuncBuilder, 'add_fn', foreign)
    module = load('slice4_producer_bound_dataclass', path)
    if replacement == 'foreign-before-class':
        assert not (module.Data(1) == module.Data(1))
    elif replacement == 'missing': monkeypatch.delattr(dataclasses._FuncBuilder, 'add_fn')
    elif replacement == 'nonfunction': monkeypatch.setattr(dataclasses._FuncBuilder, 'add_fn', object())
    elif replacement == 'staticmethod': monkeypatch.setattr(dataclasses._FuncBuilder, 'add_fn', staticmethod(original))
    elif replacement == 'default-binding': monkeypatch.setattr(original, '__kwdefaults__', {**original.__kwdefaults__, 'overwrite_error': True})
    else:
        foreign.__module__ = dataclasses.__name__
        foreign.__code__ = foreign.__code__.replace(co_filename=dataclasses.__file__)
        monkeypatch.setattr(dataclasses._FuncBuilder, 'add_fn', foreign)
    before = list(calls)
    with pytest.raises(AssertionError, match='generation producer'):
        sources.verify_loaded_sources({'native': hashlib.sha256(path.read_bytes()).hexdigest()}, {'native': path})
    assert calls == before, 'unchecked producer executed during regeneration'
    monkeypatch.delitem(sys.modules, module.__name__)


def test_native_isolated_fixed_dependencies_include_retained_and_audit_readers(tmp_path):
    import subprocess
    code = tmp_path / 'fixed-code'; code.mkdir()
    for name in ('playground_control_handoff', 'playground_control_audit', 'playground_control_authority', 'playground_control_retained', 'playground_control_resumption'):
        (code / (name + '.py')).write_bytes((ROOT / 'uv-experiment/preparation' / (name + '.py')).read_bytes())
    script = '''import runpy,sys,types
from pathlib import Path
root,code=map(Path,sys.argv[1:])
sys.path[:0]=[str(root/'docassemble_base'),str(root/'uv-experiment/executor/src')]
import docassemble_executor
docassemble_executor.__path__.append(str(root/'uv-experiment/fixture/executor/docassemble_executor'))
runner=runpy.run_path(str(root/'uv-experiment/preparation/playground_control_runner.py'))
raw={p.name:p.read_bytes() for p in code.glob('*.py')}
resumption=runner['dependencies'](types.SimpleNamespace(CODE=code),raw)
import playground_control_retained as retained
import playground_control_audit as audit
assert audit.__file__==str(code/'playground_control_audit.py')
assert audit.read_audit.__code__.co_filename==audit.__file__
assert resumption.audit_span is audit.audit_span
assert retained.__file__==str(code/'playground_control_retained.py')
assert not any(str(root/'uv-experiment/preparation')==p for p in sys.path)
assert retained.retained_read.__code__.co_filename==retained.__file__
print('fixed retained dependency loaded without script path')
'''
    result = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(ROOT), str(code)], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert result.stdout == 'fixed retained dependency loaded without script path\n'
