"""Native fixed credential boundary lifetime exclusion; no services or image claim."""
import json
import fcntl
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from docassemble_executor.admission import Admission
from docassemble_executor.authority import RuntimeLock
from docassemble_executor import resumption_capture as producer
from playground_overlay_fixture import ROOT, load
from test_playground_control_authority import authority as authority  # pytest fixture export
from test_playground_control_readback import resumed_control as resumed_control  # pytest fixture export
from test_playground_control_resumption import helper as helper, checkpoint as checkpoint  # pytest fixture exports

NATIVE_SUBPROCESS_RUN = subprocess.run


def wait_for(path, seconds=5):
    deadline = time.monotonic() + seconds
    while not path.exists():
        assert time.monotonic() < deadline
        time.sleep(.01)


def native_layout(tmp_path):
    runtime = tmp_path / 'runtime'
    (runtime / 'bin').mkdir(parents=True)
    (runtime / 'bin/python').symlink_to(Path(sys.executable).resolve())
    code = tmp_path / 'fixed-code'; code.mkdir()
    state = tmp_path / 'state'; state.mkdir()
    Admission(state).open(consumers=True)
    proof_lock_file = tmp_path / 'lock'; proof_lock_file.touch(mode=0o600)
    return SimpleNamespace(state_dir=state, runtime_venv=runtime, proof_lock_file=proof_lock_file), code


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux guardian subreaper contract')
@pytest.mark.parametrize('provision', [False, True])
def test_credential_parent_death_retains_runtime_and_provision_traffic_through_survivor_reap(tmp_path, provision):
    paths, code = native_layout(tmp_path)
    ready, helper_done, survivor_ready = [tmp_path / name for name in ('helper-ready', 'helper-done', 'survivor-ready')]
    helper_release, survivor_release = [tmp_path / name for name in ('helper-release', 'survivor-release')]
    script = '''import os,sys,time
from pathlib import Path
root=Path(__file__).parent.parent
sys.stdin.buffer.read()
if os.fork()==0:
    os.setsid();os.closerange(0,1024)
    (root/'survivor-ready').write_text(str(os.getpid()))
    while not (root/'survivor-release').exists(): time.sleep(.01)
    os._exit(0)
(root/'helper-ready').write_text(str(os.getpid()))
while not (root/'helper-release').exists():time.sleep(.01)
(root/'helper-done').touch()
'''
    (code / 'playground_control_credentials.py').write_text(script)
    controller_script = '''import runpy,sys
from pathlib import Path
from types import SimpleNamespace
import docassemble_executor
docassemble_executor.__path__.append(str(Path(sys.argv[1]).parent.parent/'fixture/executor/docassemble_executor'))
from docassemble_executor import resumption_capture as producer
sys.path.insert(0,str(Path(sys.argv[1]).parent))
runner=runpy.run_path(sys.argv[1]); producer.CODE=Path(sys.argv[2])
paths=SimpleNamespace(state_dir=Path(sys.argv[3]),runtime_venv=Path(sys.argv[4]))
import fcntl
with Path(sys.argv[6]).open('rb') as proof:
    fcntl.flock(proof,fcntl.LOCK_EX|fcntl.LOCK_NB)
    runner['credential_call'](paths,producer,{'action':sys.argv[5]},provision=sys.argv[5]=='provision',proof_lock_fd=proof.fileno())
'''
    parent = subprocess.Popen([sys.executable, '-B', '-c', controller_script,
        str(ROOT / 'uv-experiment/preparation/playground_control_runner.py'), str(code),
        str(paths.state_dir), str(paths.runtime_venv), 'provision' if provision else 'revoke', str(paths.proof_lock_file)], stderr=subprocess.DEVNULL)
    try:
        wait_for(ready); wait_for(survivor_ready)
        parent.kill(); parent.wait(timeout=5)
        assert Path('/proc/' + ready.read_text()).exists()
        with pytest.raises(BlockingIOError), RuntimeLock(paths.state_dir): pass
        assert Admission(paths.state_dir).drain(.05) is (not provision)
        assert proof_contender(paths.proof_lock_file) == 17
        helper_release.touch(); wait_for(helper_done)
        assert Path('/proc/' + survivor_ready.read_text()).exists()
        with pytest.raises(BlockingIOError), RuntimeLock(paths.state_dir): pass
        assert Admission(paths.state_dir).drain(.05) is (not provision)
        assert proof_contender(paths.proof_lock_file) == 17
        survivor_release.touch()
        deadline = time.monotonic() + 5
        while True:
            try:
                with RuntimeLock(paths.state_dir): pass
                break
            except BlockingIOError:
                assert time.monotonic() < deadline
                time.sleep(.01)
        assert Admission(paths.state_dir).drain(.1)
        assert proof_contender(paths.proof_lock_file) == 0
    finally:
        helper_release.touch(); survivor_release.touch()
        if parent.poll() is None: parent.kill()
        parent.wait(timeout=5)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux guardian subreaper contract')
def test_credential_bounded_failed_reap_never_releases_surviving_helper_exclusion(tmp_path, monkeypatch):
    paths, code = native_layout(tmp_path)
    ready, release = tmp_path / 'survivor-ready', tmp_path / 'survivor-release'
    (code / 'playground_control_credentials.py').write_text('''import os,sys,time
from pathlib import Path
root=Path(__file__).parent.parent
sys.stdin.buffer.read()
if os.fork()==0:
    os.setsid();os.closerange(0,1024)
    (root/'survivor-ready').write_text(str(os.getpid()))
    while not (root/'survivor-release').exists():time.sleep(.01)
    os._exit(0)
''')
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    runner = load('native_credential_failed_reap', ROOT / 'uv-experiment/preparation/playground_control_runner.py')
    monkeypatch.setattr(producer, 'CODE', code)
    monkeypatch.setattr(runner, 'CREDENTIAL_SECONDS', .3)
    from docassemble_executor import authority
    actual = authority.guarded_popen
    guardians = []
    def launch(*args, **kwargs):
        guardian = actual(*args, **kwargs); guardians.append(guardian); return guardian
    monkeypatch.setattr(authority, 'guarded_popen', launch)
    start = time.monotonic()
    try:
        with paths.proof_lock_file.open('rb') as proof:
            fcntl.flock(proof, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with pytest.raises(RuntimeError, match='cleanup process unavailable'):
                runner.credential_call(paths, producer, {'action': 'provision'}, provision=True, proof_lock_fd=proof.fileno())
        assert time.monotonic() - start < 2.5 and ready.exists()
        assert guardians[0].poll() is None and Path('/proc/' + ready.read_text()).exists()
        with pytest.raises(BlockingIOError), RuntimeLock(paths.state_dir): pass
        assert not Admission(paths.state_dir).drain(.05)
        assert proof_contender(paths.proof_lock_file) == 17
    finally:
        release.touch()
        for guardian in guardians: guardian.wait(timeout=5)
    with RuntimeLock(paths.state_dir): pass
    assert Admission(paths.state_dir).drain(.1)
    assert proof_contender(paths.proof_lock_file) == 0


def proof_contender(path):
    code = 'import fcntl,sys;from pathlib import Path\nwith Path(sys.argv[1]).open("rb") as handle:\n try: fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)\n except BlockingIOError: raise SystemExit(17)\n'
    result = NATIVE_SUBPROCESS_RUN([sys.executable, '-B', '-c', code, str(path)], capture_output=True, timeout=5)
    assert result.returncode in (0, 17)
    return result.returncode


@pytest.mark.parametrize('authority', ['api-boot-gates'], indirect=True)
@pytest.mark.parametrize('boundary', ['parent-death', 'failed-reap'])
def test_actual_authenticated_chain_refuses_new_cleanup_until_guardian_fully_reaps(checkpoint, tmp_path, boundary):
    from test_playground_control_resumption import PREPARATION
    worker = checkpoint
    paths, code = native_layout(tmp_path / 'lifetime')
    root = code.parent
    release, ready = root / 'release', root / 'ready'
    body = '''import os,sys,time
from pathlib import Path
root=Path(__file__).parent.parent
sys.stdin.buffer.read()
if sys.argv[1:] == ['survivor'] and os.fork()==0:
    os.setsid();os.closerange(0,1024)
    (root/'ready').touch()
    while not (root/'release').exists():time.sleep(.01)
    os._exit(0)
if sys.argv[1:] != ['survivor']:
    (root/'ready').touch()
    while not (root/'release').exists():time.sleep(.01)
'''
    # Native cleanup helper does no service operation; tests actual authority
    # survival with the same authenticated ControlResumptionChain/guardian path.
    if boundary == 'failed-reap': body = body.replace("sys.argv[1:] == ['survivor']", 'True').replace("sys.argv[1:] != ['survivor']", 'False')
    (code / 'playground_control_credentials.py').write_text(body)
    controller_script = '''import json,runpy,sys
from pathlib import Path
from types import SimpleNamespace
import docassemble_executor
docassemble_executor.__path__.append(str(Path(sys.argv[1]).parent/'fixture/executor/docassemble_executor'))
from docassemble_executor import resumption_capture as producer
prep,code,state,runtime,base=map(Path,sys.argv[1:6])
sys.path.insert(0,str(prep))
from playground_control_resumption import ControlResumptionChain
runner=runpy.run_path(str(prep/'playground_control_runner.py'))
producer.CODE=code
paths=SimpleNamespace(state_dir=state,runtime_venv=runtime)
if sys.argv[7]=='failed-reap':runner['credential_call'].__globals__['CREDENTIAL_SECONDS']=.3
with ControlResumptionChain(json.loads(sys.argv[6]),base) as chain:
    try: runner['credential_call'](paths,producer,{'action':'revoke'},provision=False,proof_lock_fd=chain.lock)
    except RuntimeError:
        if sys.argv[7]!='failed-reap':raise
        (code.parent/'parent-refused').touch()
'''
    parent = subprocess.Popen([sys.executable, '-B', '-c', controller_script, str(PREPARATION), str(code),
        str(paths.state_dir), str(paths.runtime_venv), str(worker.base), json.dumps(worker.binding), boundary],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    def contender():
        script = '''import json,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
import docassemble_executor
docassemble_executor.__path__.append(str(Path(sys.argv[1]).parent/'fixture/executor/docassemble_executor'))
from playground_control_resumption import ControlResumptionChain,ResumptionLockBusy
try:
    with ControlResumptionChain(json.loads(sys.argv[3]),Path(sys.argv[2])):pass
except ResumptionLockBusy:raise SystemExit(17)
'''
        result = NATIVE_SUBPROCESS_RUN([sys.executable, '-B', '-c', script, str(PREPARATION), str(worker.base), json.dumps(worker.binding)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        assert result.returncode in (0, 17), 'authenticated chain contender failed outside contention'
        return result.returncode
    try:
        wait_for(ready)
        if boundary == 'parent-death': parent.kill()
        else: wait_for(root / 'parent-refused')
        parent.wait(timeout=5)
        assert contender() == 17, 'surviving cleanup released authenticated chain'
        with pytest.raises(BlockingIOError), RuntimeLock(paths.state_dir): pass
        assert Admission(paths.state_dir).drain(.05), 'cleanup must not retain admission'
        release.touch()
        deadline = time.monotonic() + 5
        while contender() == 17:
            assert time.monotonic() < deadline
            time.sleep(.01)
        with RuntimeLock(paths.state_dir): pass
    finally:
        release.touch()
        if parent.poll() is None: parent.kill()
        parent.wait(timeout=5)
