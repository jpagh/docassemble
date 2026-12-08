"""Optional private supplemental event, never a product admission authority.

Only the exclusively operated disposable proof runner may arm this mechanism.
A five-second logical evidence budget precedes ordinary durable startup. Local
bounded filesystem syscalls cannot preempt pathological kernel stalls, including
at the final rename; this is not a hard wall-clock deadline. The build manifest declares sources; rebuilt-image loaded-origin tests remain a gate.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
from pathlib import Path
import pwd
import selectors
import stat
import subprocess
import time
import types
import uuid

from .resumption_authorization import SOURCE_PATHS, validate_authorization, validate_boot_identity, validate_terminal_credential
from .resumption_sources import CODE, PYTHON, fixed_path, verify_loaded_sources, validate_boot_command, decode_boot_command

ACTIVATION = 'DA_CAPTURE_CONTROL_RESUMPTION'
BASE = Path('/tmp/playground-control-proof')
REPOSITORY = Path('/repo')
from . import controller
EXECUTOR_CODE = Path(controller.__file__).parent
# Resolved installed shared-schema namespace, not the mutable runtime namespace.
import importlib.util
_shared_spec = importlib.util.find_spec('docassemble.base.managed_json')
if _shared_spec is None or _shared_spec.origin is None:
    raise ImportError('managed shared-schema source origin unavailable')
SHARED_CODE = Path(_shared_spec.origin).resolve().parent
MAX_BYTES = 2 * 1024 * 1024
BUDGET_NS = 5_000_000_000
CLEANUP_SECONDS = 0.1


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def decode(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate capture field')
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=pairs)
    if not isinstance(value, dict) or canonical(value) != raw:
        raise ValueError('noncanonical capture input')
    return value


def open_directory(path):
    assert path.is_absolute() and '..' not in path.parts
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def trusted_bytes(path, *, private=False, max_bytes=MAX_BYTES):
    parent = open_directory(path.parent)
    fd = None
    try:
        directory_info = os.fstat(parent)
        assert directory_info.st_uid == 0 and not directory_info.st_mode & 0o022
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        before = os.fstat(fd)
        assert stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_size <= max_bytes, (
            f'trusted source metadata refused: path={path} type={stat.S_IFMT(before.st_mode)} '
            f'nlink={before.st_nlink} size={before.st_size}')
        assert before.st_uid == 0
        assert (stat.S_IMODE(before.st_mode) == 0o600 if private else not before.st_mode & 0o022), (
            f'trusted source permissions refused: path={path} mode={oct(stat.S_IMODE(before.st_mode))} private={private}')
        chunks, size = [], 0
        while raw := os.read(fd, min(65536, max_bytes + 1 - size)):
            chunks.append(raw)
            size += len(raw)
            assert size <= max_bytes
        after, named = os.fstat(fd), os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        assert (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        assert (after.st_dev, after.st_ino) == (named.st_dev, named.st_ino) and size == after.st_size
        current = open_directory(path.parent)
        try:
            assert (os.fstat(current).st_dev, os.fstat(current).st_ino) == (os.fstat(parent).st_dev, os.fstat(parent).st_ino)
        finally:
            os.close(current)
        return b''.join(chunks)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent)


def observe_boot():
    """Actual PID1 kernel incarnation and direct executor topology, not hostname."""
    assert os.getpid() == 1 and os.geteuid() == 0
    namespace = os.stat('/proc/1/ns/pid')
    fields = Path('/proc/1/stat').read_text().rsplit(')', 1)[-1].split()
    command_raw = Path('/proc/1/cmdline').read_bytes()
    validate_boot_command(decode_boot_command(command_raw), os.readlink('/proc/1/exe'))
    boot = {'kernel_boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
            'pid_namespace': {'device': namespace.st_dev, 'inode': namespace.st_ino},
            'pid1_start_tick': fields[19], 'executable': os.readlink('/proc/1/exe'),
            'topology': 'root-pid1-executor', 'pid': 1, 'euid': 0}
    validate_boot_identity(boot)
    return boot


def checked_fixed_sources(authorization):
    """Build declaration plus actual fixed bytes; not loaded-image attestation."""
    manifest = decode(trusted_bytes(CODE / 'build-sources.json', private=True))
    assert set(manifest) == {'format', 'producer_sources', 'python'} and type(manifest['format']) is int and manifest['format'] == 1
    assert manifest['python'] == PYTHON and canonical(manifest['producer_sources']) == canonical(authorization['producer_sources'])
    sources = authorization['producer_sources']
    assert set(sources) == set(SOURCE_PATHS)
    fixed_raw = {}
    for name in SOURCE_PATHS:
        path = fixed_path(name, EXECUTOR_CODE, SHARED_CODE, CODE)
        raw = trusted_bytes(path)
        assert sha(raw) == sources[name], 'fixed producer source mismatch'
        if name.startswith('uv-experiment/preparation/'):
            fixed_raw[Path(name).name] = raw
    verify_loaded_sources(sources, {name: fixed_path(name, EXECUTOR_CODE, SHARED_CODE, CODE) for name in SOURCE_PATHS})
    return fixed_raw


def load_handoff(raw):
    # Compile exactly the checked bytes, never import a mounted callback or pyc.
    module = types.ModuleType('capture_private_handoff')
    module.__file__ = str(CODE / 'playground_control_handoff.py')
    exec(compile(raw, module.__file__, 'exec', dont_inherit=True), module.__dict__)
    return module


def _remaining(deadline):
    remaining = deadline - time.monotonic_ns()
    if remaining <= 0:
        raise TimeoutError('capture deadline')
    return remaining / 1_000_000_000


def database_input(context):
    """Password-preserving connection DATA, serialized only over private stdin."""
    override = os.environ.get('DA_PREPARATION_DATABASE_URL')
    if override:
        return {'url': override}
    db = context.db
    return {name: getattr(db, name) for name in ('host', 'port', 'user', 'password', 'name')}


def collect_child(payload, deadline):
    """Fixed child, bounded pipes and whole parent deadline, no inherited leases."""
    raw = canonical(payload)
    assert len(raw) <= MAX_BYTES
    _remaining(deadline)
    configured_user = os.environ.get('DA_ENVIRONMENT_USER')
    account = pwd.getpwnam('da-environment' if configured_user is None else configured_user)
    assert account.pw_uid != 0, 'audit preparation worker must be nonroot'
    env = {key: value for key, value in os.environ.items() if not key.startswith(('DA_', 'UV_', 'PYTHON'))}
    # Ownership identity only, from trusted parent config, never caller payload
    # or activation/credentials. The fixed child resolves the same exact account.
    if configured_user is not None:
        env['DA_ENVIRONMENT_USER'] = configured_user
    env.update(PYTHONDONTWRITEBYTECODE='1')
    child = None
    accepted = False
    try:
        child = subprocess.Popen([PYTHON, '-I', '-B', str(CODE / 'playground_control_collector.py')],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 close_fds=True, env=env, start_new_session=True)
        assert child.stdin is not None and child.stdout is not None
        os.set_blocking(child.stdin.fileno(), False)
        os.set_blocking(child.stdout.fileno(), False)
        chunks, size, sent = [], 0, 0
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdin, selectors.EVENT_WRITE, 'input')
            selector.register(child.stdout, selectors.EVENT_READ, 'output')
            while selector.get_map():
                for key, _ in selector.select(_remaining(deadline)):
                    _remaining(deadline)
                    if key.data == 'input':
                        sent += os.write(key.fd, raw[sent:sent + 65536])
                        if sent == len(raw):
                            selector.unregister(child.stdin)
                            child.stdin.close()
                    else:
                        data = os.read(key.fd, min(65536, MAX_BYTES + 1 - size))
                        if not data:
                            selector.unregister(child.stdout)
                        else:
                            size += len(data)
                            assert size <= MAX_BYTES, 'collector output bound'
                            chunks.append(data)
            code = child.wait(timeout=_remaining(deadline))
        assert code == 0, 'collector failed'
        _remaining(deadline)
        result = decode(b''.join(chunks))
        accepted = True
        return result
    finally:
        if child is not None:
            # Never unbounded wait. PID1's ordinary reaper owns any late zombie.
            if not accepted or child.poll() is None:
                try:
                    os.killpg(child.pid, 15)
                except ProcessLookupError:
                    pass
                try:
                    child.wait(timeout=CLEANUP_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
                # Reaping the leader does not prove its pipe-holding descendants
                # exited. Escalate the failed collection group independently.
                try:
                    os.killpg(child.pid, 9)
                except ProcessLookupError:
                    pass
                try:
                    child.wait(timeout=CLEANUP_SECONDS)
                except subprocess.TimeoutExpired:
                    pass
            for stream in (child.stdin, child.stdout):
                if stream is not None:
                    stream.close()


def rename_no_replace(directory, temporary, final):
    """Linux same-directory atomic commit; no racy existence check or late fsync."""
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    rename.restype = ctypes.c_int
    if rename(directory, temporary.encode(), directory, final.encode(), 1) != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


class BootCaptureSession:
    """Boot-local single use. Only admission's noninheritable inode survives seal."""
    def __init__(self, handoff, chain, authorization, authorization_raw, boot, locator_raw):
        self.handoff, self.chain = handoff, chain
        self.authorization, self.authorization_raw = authorization, authorization_raw
        self.boot, self.locator_raw = boot, locator_raw
        self.session_id = uuid.uuid4().hex
        self.admission_fd = None
        self.attempted = self.sealed = False

    def close(self):
        if self.chain is not None:
            self.chain.__exit__()
            self.chain = None
        if self.admission_fd is not None:
            os.close(self.admission_fd)
            self.admission_fd = None

    def capture(self, context, reconciliation, resumption, checks, schema):
        if self.attempted or self.chain is None:
            return
        self.attempted = True
        start = time.monotonic_ns()
        deadline = start + BUDGET_NS
        pending = []
        try:
            h, chain = self.handoff, self.chain
            admission = context.paths.state_dir / 'admission.json'
            parent = h._open_directory(admission.parent)
            try:
                self.admission_fd = os.open(admission.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
                info = h._metadata(self.admission_fd, modes=(0o644,))
                h._same_path(self.admission_fd, parent, admission.name)
            finally:
                os.close(parent)
            assert not os.get_inheritable(self.admission_fd)
            identity = {'device': info.st_dev, 'inode': info.st_ino}
            paths = {name: str(getattr(context.paths, name)) for name in ('state_dir', 'run_dir', 'status_file', 'journal_file', 'applied_file')}
            # Fixed private file: no authorization-selected path/callback. Never
            # retain the credential on this boot-lifetime session or in proof.
            credential = decode(trusted_bytes(BASE / chain.binding['run_id'] / 'terminal-credential.json', private=True, max_bytes=4096))
            validate_terminal_credential(credential, self.authorization, sha(self.authorization_raw),
                                         chain.previous['proof']['authority'], time.monotonic_ns())
            payload = {'format': 1, 'authorization': self.authorization, 'authorization_sha256': sha(self.authorization_raw),
                       'original': chain.previous['proof']['authority'], 'boot': self.boot, 'session_id': self.session_id,
                       'reconciliation': reconciliation, 'resumption': resumption, 'role_checks': [check.to_dict() for check in checks],
                       'schema': schema.to_dict(), 'admission_identity': identity, 'paths': paths,
                       'database': database_input(context), 'terminal_credential': credential,
                       'prefix': context.config.get('db', {}).get('table prefix') or '',
                       'port': context.paths.web_port, 'started_ns': start, 'deadline_ns': deadline}
            output = collect_child(payload, deadline)
            assert credential['api_key'].encode() not in canonical(output)
            assert set(output) == {'format', 'authorization_sha256', 'session_id', 'event', 'audit_hex'}
            assert type(output['format']) is int and output['format'] == 1
            assert output['authorization_sha256'] == sha(self.authorization_raw) and output['session_id'] == self.session_id
            event = output['event']
            assert event['boot'] == self.boot and event['nonce'] == self.authorization['nonce'] and event['session_id'] == self.session_id
            assert event['reconciliation'] == reconciliation and event['resumption'] == resumption
            assert event['role_checks'] == payload['role_checks'] and event['schema'] == payload['schema']
            assert event['admission_identity'] == identity
            assert event['collection']['started_ns'] == start and start <= event['collection']['finished_ns'] <= deadline
            audit = bytes.fromhex(output['audit_hex'])
            assert len(audit) <= MAX_BYTES
            chain._paths()
            assert h.checked_read(chain.directory, 'authorization.json') == self.authorization_raw
            assert h.checked_read(chain.base_fd, 'armed.json') == self.locator_raw
            assert chain._completion('checkpoint-complete.json')[1] == self.authorization['checkpoint_sha256']
            assert observe_boot() == self.boot
            named = admission.stat(follow_symlinks=False)
            assert (named.st_dev, named.st_ino) == (info.st_dev, info.st_ino)
            record = {'format': 1, 'binding': chain.binding, 'authorization_sha256': sha(self.authorization_raw),
                      'checkpoint_sha256': self.authorization['checkpoint_sha256'], 'proof_sha256': self.authorization['proof_sha256'],
                      'audit_sha256': sha(audit), 'event': event}
            # Audit is durable before the record that references it becomes visible.
            audit_tmp = self._prepare('audit', audit, pending, deadline)
            _remaining(deadline)
            rename_no_replace(chain.directory, audit_tmp, 'resumption-audit.bin')
            pending.remove(audit_tmp)
            _remaining(deadline)
            os.fsync(chain.directory)
            _remaining(deadline)
            assert h.checked_read(chain.directory, 'resumption-audit.bin') == audit
            _remaining(deadline)
            record_raw = canonical(record)
            record_tmp = self._prepare('event', record_raw, pending, deadline)
            chain._paths()
            _remaining(deadline)
            os.fsync(chain.directory)
            _remaining(deadline)
            # Last fallible operation determining success. No cleanup/fsync/read
            # after this transition may retroactively turn the seal into failure.
            rename_no_replace(chain.directory, record_tmp, 'resumption-event.json')
            self.sealed = True
        except Exception:
            pass  # Supplemental evidence never invalidates admitted normal state.
        finally:
            if not self.sealed:
                for temporary in pending:
                    try:
                        os.unlink(temporary, dir_fd=self.chain.directory)
                    except OSError:
                        pass
            if self.chain is not None:
                try:
                    self.chain.__exit__()
                except OSError:
                    pass
                self.chain = None
            if not self.sealed and self.admission_fd is not None:
                try:
                    os.close(self.admission_fd)
                except OSError:
                    pass
                self.admission_fd = None

    def _prepare(self, kind, raw, pending, deadline):
        assert len(raw) <= MAX_BYTES
        name = '.capture-' + kind + '-' + self.session_id
        _remaining(deadline)
        pending.append(name)
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=self.chain.directory)
        with os.fdopen(fd, 'wb') as stream:
            _remaining(deadline)
            stream.write(raw)
            stream.flush()
            _remaining(deadline)
            os.fsync(stream.fileno())
        _remaining(deadline)
        assert self.handoff.checked_read(self.chain.directory, name) == raw
        _remaining(deadline)
        return name


def begin_boot_capture(activation: str | None) -> BootCaptureSession | None:
    """No locator means no claim, no directory creation and no preparation import."""
    if activation != 'true':
        return None
    base = chain = None
    try:
        try:
            base = open_directory(BASE)
        except FileNotFoundError:
            return None
        info = os.fstat(base)
        assert os.geteuid() == 0 and info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o700
        try:
            os.stat('armed.json', dir_fd=base, follow_symlinks=False)
        except FileNotFoundError:
            return None
        # Fixed slot BEFORE decoding even locator. Invalid input cannot be repaired.
        claim = os.open('producer.started', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=base)
        with os.fdopen(claim, 'wb') as stream:
            stream.write(canonical({'format': 1}))
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(base)
        locator_raw = trusted_bytes(BASE / 'armed.json', private=True)
        locator = decode(locator_raw)
        assert set(locator) == {'run_id', 'authorization_sha256'}
        from .resumption_authorization import _hex
        _hex(locator['run_id'], 32)
        _hex(locator['authorization_sha256'])
        directory = open_directory(BASE / locator['run_id'])
        try:
            directory_info = os.fstat(directory)
            assert directory_info.st_uid == 0 and stat.S_IMODE(directory_info.st_mode) == 0o700
        finally:
            os.close(directory)
        authorization_raw = trusted_bytes(BASE / locator['run_id'] / 'authorization.json', private=True)
        authorization = decode(authorization_raw)
        validate_authorization(authorization, authorization['binding'])
        assert sha(authorization_raw) == locator['authorization_sha256'] and authorization['binding']['run_id'] == locator['run_id']
        fixed_raw = checked_fixed_sources(authorization)
        # Validate source identities BEFORE executing any preparation dependency.
        h = load_handoff(fixed_raw['playground_control_handoff.py'])
        # Existing chain authentication without importing authority or SQL policy.
        chain = h.ControlHandoff(authorization['binding'], 'control-checkpoint', BASE)
        chain.parent = h._open_directory(BASE.parent)
        chain.base_fd = os.open(BASE.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=chain.parent)
        chain.directory = os.open(locator['run_id'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=chain.base_fd)
        chain.lock = os.open('lock', os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=chain.directory)
        h._metadata(chain.lock)
        h.fcntl.flock(chain.lock, h.fcntl.LOCK_EX | h.fcntl.LOCK_NB)
        chain.previous, checkpoint_hash = chain._completion('checkpoint-complete.json')
        assert checkpoint_hash == authorization['checkpoint_sha256']
        assert sha(canonical(chain.previous['proof'])) == authorization['proof_sha256']
        started = h.checked_read(chain.directory, 'authorization.started')
        assert h._decode(started) == {'format': 1, 'binding': chain.binding} and sha(started) == authorization['started_sha256']
        assert h.source_sha256(REPOSITORY / 'uv-experiment/preparation') == chain.binding['source_sha256']
        boot = observe_boot()
        assert boot['executable'] == authorization['preboot']['executable']
        assert any(boot[name] != authorization['preboot'][name] for name in ('kernel_boot_id', 'pid_namespace', 'pid1_start_tick'))
        assert h.checked_read(chain.base_fd, 'armed.json') == locator_raw and h.checked_read(chain.directory, 'authorization.json') == authorization_raw
        return BootCaptureSession(h, chain, authorization, authorization_raw, boot, locator_raw)
    except Exception:
        if chain is not None:
            chain.__exit__()
        return None
    finally:
        if base is not None:
            os.close(base)
