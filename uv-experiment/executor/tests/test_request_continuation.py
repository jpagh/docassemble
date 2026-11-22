"""Timeout exit interface and trusted guardian-bound atomic receipt tests."""
import fcntl
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import time
import uuid

import pytest

from docassemble_executor.request_continuation import write_timeout_receipt, receipt_directory, TIMEOUT_EXITS, trusted_receipt_uids


@pytest.mark.parametrize('exit_code', [0, 1, 80, 84])
def test_unexpected_runtime_exit_never_records_failure(tmp_path, exit_code):
    assert write_timeout_receipt(tmp_path, tmp_path / 'missing', {}, exit_code) is False
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.geteuid() not in trusted_receipt_uids(), reason='trusted receipt writer requires root or da-environment')
@pytest.mark.parametrize('exit_code', [81, 82, 83])
def test_timeout_receipt_is_fixed_private_atomic_and_singleton_bound(tmp_path, exit_code, monkeypatch):
    from docassemble_executor import request_continuation as runtime
    original_open = os.open
    delegated = []
    def observe_open(path, *args, **kwargs):
        fd = original_open(path, *args, **kwargs)
        if Path(path) == tmp_path or kwargs.get("dir_fd") is not None:
            delegated.append(fd)
        return fd
    monkeypatch.setattr(runtime.os, "open", observe_open)
    singleton = tmp_path / 'singleton'
    singleton.touch()
    captured = {'id': str(uuid.uuid4()), 'fence': 7, 'result_digest': 'a' * 64}
    with singleton.open('r') as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert write_timeout_receipt(tmp_path, singleton, captured, exit_code) is False
    assert write_timeout_receipt(tmp_path, singleton, captured, exit_code)
    assert delegated, "allowed receipt IO must delegate to actual os.open"
    directory = receipt_directory(tmp_path)
    assert directory.stat().st_uid == os.geteuid() and directory.stat().st_mode & 0o077 == 0
    files = list(directory.iterdir())
    assert len(files) == 1
    assert files[0].stat().st_mode & 0o077 == 0
    record = json.loads(files[0].read_text())
    assert set(record) == {'request_id', 'captured_fence', 'result_digest', 'exit_code', 'reason', 'timestamp', 'singleton_held'}
    assert record['singleton_held'] and record['reason'] == TIMEOUT_EXITS[exit_code]
    assert record['captured_fence'] == 7 and abs(record['timestamp'] - time.time()) < 5
    assert write_timeout_receipt(tmp_path, singleton, captured, exit_code) is False


@pytest.mark.skipif(os.geteuid() not in trusted_receipt_uids(), reason='trusted receipt writer requires root or da-environment')
def test_concurrent_timeout_writers_create_exactly_one_receipt(tmp_path):
    singleton = tmp_path / 'singleton'
    singleton.touch()
    captured = {'id': str(uuid.uuid4()), 'fence': 7, 'result_digest': 'a' * 64}
    with ThreadPoolExecutor(2) as pool:
        writes = list(pool.map(lambda _: write_timeout_receipt(tmp_path, singleton, captured, 81), range(2)))
    assert writes.count(True) == 1
    assert len(list(receipt_directory(tmp_path).iterdir())) == 1


def test_runtime_engine_owns_constant_connection_and_transaction_timeouts():
    source = Path(__file__).resolve().parents[3] / 'docassemble_webapp/docassemble/webapp/packages/managed_requests.py'
    namespace = {'__name__': 'timeout_contract'}
    exec(compile(source.read_text(), str(source), 'exec'), namespace)
    from sqlalchemy.exc import OperationalError
    from types import SimpleNamespace
    for code, expected in [('55P03', 81), ('57014', 82), ('40001', None)]:
        error = OperationalError(None, None, SimpleNamespace(pgcode=code))
        assert namespace['timeout_exit'](error) == expected
    engine = namespace['continuation_engine']('postgresql+psycopg2://localhost/disposable')
    assert engine.dispatch.begin
    assert 'connect_args=dict(connect_args or {}, connect_timeout=5)' in source.read_text()
    assert 'SET LOCAL lock_timeout = 10000' in source.read_text()
    assert 'SET LOCAL statement_timeout = 30000' in source.read_text()
    engine.dispose()


@pytest.mark.parametrize('uid', [33, 12345])
def test_receipt_directory_rejects_untrusted_writer_identity(tmp_path, uid):
    """Actual dropped identities, not a mock of geteuid or the security decision."""
    from docassemble.base.managed_preparation import PreparationError
    if os.geteuid() == 0:
        script = """
import os
from pathlib import Path
from docassemble.base.managed_preparation import PreparationError
from docassemble_executor.request_continuation import receipt_directory
os.setgroups([])
os.setgid(12345)
os.setuid(UID)
try:
    receipt_directory(Path(STATE))
except PreparationError as error:
    assert str(error) == 'request timeout receipt writer invalid'
else:
    raise AssertionError('untrusted receipt writer accepted')
""".replace('UID', str(uid)).replace('STATE', repr(str(tmp_path)))
        subprocess.run([sys.executable, '-c', script], check=True)
    else:
        assert os.geteuid() not in trusted_receipt_uids() and os.geteuid() != 33
        with pytest.raises(PreparationError, match='^request timeout receipt writer invalid$'):
            receipt_directory(tmp_path)
    assert not list(tmp_path.iterdir())



@pytest.mark.skipif(os.geteuid() not in trusted_receipt_uids(), reason='trusted receipt writer requires root or da-environment')
def test_discovery_reaps_only_expired_crash_left_temporary_receipts(tmp_path):
    from docassemble_executor.request_continuation import consume_timeout_receipts
    directory = receipt_directory(tmp_path)
    old, recent = directory / '.old', directory / '.recent'
    old.write_text('incomplete')
    recent.write_text('incomplete')
    os.utime(old, (time.time() - 86401, time.time() - 86401))
    assert consume_timeout_receipts(object(), tmp_path) == set()
    assert not old.exists() and recent.exists()


@pytest.mark.skipif(os.geteuid() not in trusted_receipt_uids(), reason='parent checks require trusted receipt writer')
@pytest.mark.parametrize('parent', ['symlink', 'file', 'group-writable', 'other-writable', 'wrong-owner'])
@pytest.mark.parametrize('entry', ['create', 'consume'])
def test_receipt_authority_rejects_untrusted_state_dir_before_child_creation(tmp_path, parent, entry):
    from docassemble.base.managed_preparation import PreparationError
    from docassemble_executor.request_continuation import consume_timeout_receipts
    state = tmp_path / 'state'
    if parent == 'symlink':
        state.symlink_to(tmp_path, target_is_directory=True)
    elif parent == 'file':
        state.touch()
    else:
        state.mkdir(mode=0o700)
        if parent == 'wrong-owner':
            if os.geteuid() != 0:
                pytest.skip('wrong-owner fixture requires root chown')
            os.chown(state, 12345, 12345)
        else:
            state.chmod(0o720 if parent == 'group-writable' else 0o702)
    with pytest.raises(PreparationError, match='ownership invalid'):
        if entry == 'create':
            receipt_directory(state)
        else:
            consume_timeout_receipts(object(), state)
    assert not (tmp_path / 'request-timeouts').exists()
    if state.is_dir() and not state.is_symlink():
        assert not (state / 'request-timeouts').exists()


@pytest.mark.skipif(os.geteuid() not in trusted_receipt_uids(), reason='replacement check requires trusted receipt writer')
def test_write_timeout_receipt_rejects_parent_replacement_during_atomic_write(tmp_path, monkeypatch):
    from docassemble.base.managed_preparation import PreparationError
    state = tmp_path / 'state'
    state.mkdir(mode=0o700)
    singleton = state / 'singleton'
    singleton.touch()
    original_dump = json.dump
    def replace_parent(*args, **kwargs):
        original_dump(*args, **kwargs)
        state.rename(tmp_path / 'old-state')
        state.mkdir(mode=0o700)
    monkeypatch.setattr(json, 'dump', replace_parent)
    with pytest.raises(PreparationError, match='ownership invalid'):
        write_timeout_receipt(state, singleton, {'id': str(uuid.uuid4()), 'fence': 1, 'result_digest': 'a' * 64}, 81)
    assert not list((tmp_path / 'old-state' / 'request-timeouts').iterdir())
    assert not list(state.iterdir())


@pytest.mark.skipif(os.geteuid() != 0, reason='real da-environment subprocess fixture requires root setuid/chown')
def test_receipt_authority_accepts_real_da_environment_writer():
    import pwd
    import tempfile
    daemon = pwd.getpwnam('da-environment')
    with tempfile.TemporaryDirectory(prefix='ticket27-da-environment-') as directory:
        state = Path(directory)
        os.chown(state, daemon.pw_uid, daemon.pw_gid)
        script = """
import os
from pathlib import Path
from docassemble_executor.request_continuation import write_timeout_receipt
os.setgroups([])
os.setgid(GID)
os.setuid(UID)
state = Path(STATE)
singleton = state / 'singleton'
singleton.touch()
assert write_timeout_receipt(state, singleton, {'id':'a2e975ad-e5cc-4ad0-a7d4-5d2ee051b5e9', 'fence':1, 'result_digest':'a'*64}, 81)
assert (state / 'request-timeouts').stat().st_uid == UID
""".replace('GID', str(daemon.pw_gid)).replace('UID', str(daemon.pw_uid)).replace('STATE', repr(directory))
        subprocess.run([sys.executable, '-c', script], check=True)


@pytest.mark.skipif(os.geteuid() != 0, reason='owned untrusted-UID fixture requires root chown/setuid')
@pytest.mark.parametrize('uid', [33, 12345])
@pytest.mark.parametrize('entry', ['create', 'consume'])
@pytest.mark.parametrize('boundary', ['ordering', 'diagnostic'])
def test_receipt_authority_writer_gate_precedes_owned_parent_io(uid, entry, boundary):
    """Owned accessible parents cannot mask the writer gate or its ordering."""
    import tempfile
    with tempfile.TemporaryDirectory(prefix='ticket27-owned-writer-') as directory:
        state = Path(directory)
        # Everything is accessible and private to the real untrusted writer.
        child = state / 'request-timeouts'
        child.mkdir(mode=0o700)
        singleton = state / 'singleton'
        singleton.touch()
        for path in (state, child, singleton):
            os.chown(path, uid, uid)
        script = """
import json, os, time
from pathlib import Path
from docassemble.base.managed_preparation import PreparationError
from docassemble_executor import request_continuation as runtime
os.setgroups([])
os.setgid(UID)
os.setuid(UID)
state = Path(STATE)
receipt = state / 'request-timeouts' / 'a2e975ad-e5cc-4ad0-a7d4-5d2ee051b5e9.json'
receipt.write_text(json.dumps({'request_id': receipt.stem, 'captured_fence': 1,
    'result_digest': 'a' * 64, 'exit_code': 81, 'reason': 'lock_timeout',
    'timestamp': time.time(), 'singleton_held': True}))
receipt.chmod(0o600)
assert state.stat().st_uid == UID and receipt.stat().st_uid == UID
assert state.stat().st_mode & 0o077 == 0
original_open = runtime.os.open
opens = []
def observe_open(path, *args, **kwargs):
    # Only this state's paths; resolve relative opens against their actual FD.
    resolved = Path(os.fsdecode(path))
    if not resolved.is_absolute() and kwargs.get('dir_fd') is not None:
        resolved = Path(os.readlink('/proc/self/fd/' + str(kwargs['dir_fd']))) / resolved
    under_state = resolved == state or state in resolved.parents
    if under_state:
        opens.append(os.fsdecode(path))
    return original_open(path, *args, **kwargs)
runtime.os.open = observe_open
try:
    if ENTRY == 'create':
        runtime.write_timeout_receipt(state, state / 'singleton',
            {'id':receipt.stem, 'fence':1, 'result_digest':'a'*64}, 81)
    else:
        runtime.consume_timeout_receipts(object(), state)
except PreparationError as error:
    diagnostic = str(error)
else:
    raise AssertionError('untrusted receipt authority accepted')
finally:
    runtime.os.open = original_open
print('receipt boundary diagnostic:', diagnostic, flush=True)
if BOUNDARY == 'ordering':
    assert not opens, 'writer gate reached receipt filesystem IO: ' + repr(opens)
else:
    assert diagnostic == 'request timeout receipt writer invalid', diagnostic
assert json.loads(receipt.read_text())['reason'] == 'lock_timeout'
""".replace('UID', str(uid)).replace('STATE', repr(directory)).replace('ENTRY', repr(entry)).replace('BOUNDARY', repr(boundary))
        subprocess.run([sys.executable, '-c', script], check=True)


@pytest.mark.skipif(os.geteuid() not in trusted_receipt_uids(), reason='file replacement check requires trusted writer')
@pytest.mark.parametrize('replacement', ['temp-write', 'temp-rename', 'final-name', 'mode', 'hardlink'])
def test_write_timeout_receipt_rejects_replaced_temp_inode(tmp_path, monkeypatch, replacement):
    from docassemble.base.managed_preparation import PreparationError
    from docassemble_executor import request_continuation as runtime
    singleton = tmp_path / 'singleton'
    singleton.touch()
    captured = {'id': str(uuid.uuid4()), 'fence': 1, 'result_digest': 'a' * 64}
    original_dump, original_replace = json.dump, os.replace
    injections = []
    def replace_temp(record, stream, **kwargs):
        original_dump(record, stream, **kwargs)
        temporary = next((tmp_path / 'request-timeouts').iterdir())
        if replacement == 'temp-write':
            temporary.unlink()
            temporary.write_text(json.dumps(dict(record, exit_code=82, reason='statement_timeout')))
            temporary.chmod(0o600)
        elif replacement == 'mode':
            temporary.chmod(0o644)
        elif replacement == 'hardlink':
            os.link(temporary, tmp_path / 'extra-link')
        if replacement in ('temp-write', 'mode', 'hardlink'):
            injections.append(True)
    def replace_at_rename(source, target, **kwargs):
        directory = kwargs['src_dir_fd']
        if replacement == 'temp-rename':
            os.unlink(source, dir_fd=directory)
            fd = os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            with os.fdopen(fd, 'w') as stream:
                stream.write('substituted')
        original_replace(source, target, **kwargs)
        if replacement == 'final-name':
            os.unlink(target, dir_fd=directory)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
            with os.fdopen(fd, 'w') as stream:
                stream.write('substituted')
        if replacement in ('temp-rename', 'final-name'):
            injections.append(True)
    monkeypatch.setattr(json, 'dump', replace_temp)
    monkeypatch.setattr(os, 'replace', replace_at_rename)
    with pytest.raises(PreparationError, match='^request timeout receipt identity invalid$'):
        runtime.write_timeout_receipt(tmp_path, singleton, captured, 81)
    assert injections == [True], 'race injection must delegate the original write/rename'
    assert not list((tmp_path / 'request-timeouts').iterdir())


@pytest.mark.skipif(os.geteuid() not in trusted_receipt_uids(), reason='exclusive temp creation requires trusted writer')
def test_write_timeout_receipt_refuses_preexisting_temp_name(tmp_path, monkeypatch):
    from docassemble.base.managed_preparation import PreparationError
    from docassemble_executor import request_continuation as runtime
    fixed = uuid.UUID('a2e975ad-e5cc-4ad0-a7d4-5d2ee051b5e9')
    directory = receipt_directory(tmp_path)
    temporary = directory / ('.' + fixed.hex)
    temporary.write_text('existing')
    temporary.chmod(0o600)
    singleton = tmp_path / 'singleton'
    singleton.touch()
    monkeypatch.setattr(runtime.uuid, 'uuid4', lambda: fixed)
    with pytest.raises(PreparationError, match='^request timeout receipt ownership invalid$'):
        write_timeout_receipt(tmp_path, singleton, {'id': str(fixed), 'fence': 1, 'result_digest': 'a' * 64}, 81)
    assert temporary.read_text() == 'existing'
    assert not (directory / (str(fixed) + '.json')).exists()
