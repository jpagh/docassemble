"""Fixed root arm/seal/credential runner boundary. No install-stage dispatch.

Trusted runner owns one no-auto-restart container exclusively. This helper never
changes admission, runtime selection, installation or observers. The secret file
is local data only and is never a successful response or export member.
"""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

MAX_BYTES = 2 * 1024 * 1024
CREDENTIAL_SECONDS = 30
DIAGNOSTICS = None
STAGE = 'source'
ACTION = None
FAILURE = None


def source_loaders():
    # Never accept firstparty stale bytecode from the independent tooling venv.
    original = importlib.machinery.SourceFileLoader.get_code
    def get_code(loader, fullname):
        if fullname.startswith(('docassemble_executor', 'docassemble.base.managed_')):
            return compile(Path(loader.get_filename(fullname)).read_bytes(), loader.get_filename(fullname), 'exec', dont_inherit=True)
        return original(loader, fullname)
    importlib.machinery.SourceFileLoader.get_code = get_code


def dependencies(producer, sources):
    import types
    for name in ('playground_control_handoff', 'playground_control_audit', 'playground_control_authority', 'playground_control_retained', 'playground_control_resumption'):
        module = types.ModuleType(name)
        module.__file__ = str(producer.CODE / (name + '.py'))
        sys.modules[name] = module
        exec(compile(sources[name + '.py'], module.__file__, 'exec', dont_inherit=True), module.__dict__)
    return sys.modules['playground_control_resumption']


def current_boot():
    from docassemble_executor.resumption_authorization import validate_boot_identity
    command_raw = Path('/proc/1/cmdline').read_bytes()
    from docassemble_executor.resumption_sources import validate_boot_command, decode_boot_command
    validate_boot_command(decode_boot_command(command_raw), os.readlink('/proc/1/exe'))
    uid = next(line for line in Path('/proc/1/status').read_text().splitlines() if line.startswith('Uid:')).split()[1:]
    assert uid == ['0', '0', '0', '0']
    namespace = os.stat('/proc/1/ns/pid')
    value = {'kernel_boot_id': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
             'pid_namespace': {'device': namespace.st_dev, 'inode': namespace.st_ino},
             'pid1_start_tick': Path('/proc/1/stat').read_text().rsplit(')', 1)[-1].split()[19],
             'executable': os.readlink('/proc/1/exe'), 'topology': 'root-pid1-executor', 'pid': 1, 'euid': 0}
    validate_boot_identity(value)
    return value


def verify_tooling(producer, manifest):
    from docassemble_executor.resumption_sources import SOURCE_PATHS, fixed_path
    assert sys.executable == producer.PYTHON and sys.version_info[:3] == (3, 14, 4), 'tooling origin/version mismatch'
    for name in SOURCE_PATHS:
        if name.startswith('uv-experiment/executor/src/docassemble_executor/'):
            module = 'docassemble_executor.' + Path(name).stem
            if Path(name).stem == '__init__': module = 'docassemble_executor'
        elif name.startswith('docassemble_base/docassemble/base/'):
            module = 'docassemble.base.' + Path(name).stem
        else:
            continue
        spec = importlib.util.find_spec(module)
        assert spec is not None and spec.origin == str(fixed_path(name, producer.EXECUTOR_CODE, producer.SHARED_CODE, producer.CODE)), 'installed firstparty origin mismatch'
        assert isinstance(spec.loader, importlib.machinery.SourceFileLoader), 'installed firstparty loader mismatch'
    from importlib.metadata import version
    for name, expected in {'PyYAML': '6.0.3', 'packaging': '25.0', 'tomli-w': '1.2.0', 'psycopg2-binary': '2.9.12', 'sqlalchemy': '2.0.43'}.items():
        assert version(name) == expected, 'tooling dependency version mismatch'
    return producer.checked_fixed_sources(manifest)


def credential_call(paths, producer, payload, *, provision, original=None, proof_lock_fd=None, observation=None):
    """One RuntimeLock from verification through guarded helper's actual lifetime.

    Provision also retains ordinary consumer traffic admission. Cleanup alone
    omits that lease, never opens admission, and executes only run-bound revoke.
    The guardian also retains the existing run lock so interrupted issue/cleanup
    cannot overlap. Authority FDs belong to the guardian, not the runtime helper.
    """
    global STAGE, FAILURE
    STAGE = 'source'
    FAILURE = None
    from contextlib import ExitStack
    from docassemble_executor.authority import RuntimeLock, guarded_popen
    from docassemble_executor.admission import Admission
    from playground_control_handoff import material_json, credential_input
    assert payload['action'] == ('provision' if provision else 'revoke')
    with ExitStack() as leases:
        traffic_fd = None
        if provision:
            STAGE = 'admission'
            traffic_fd = leases.enter_context(Admission(paths.state_dir).lease(consumer=True))
            assert traffic_fd is not None, 'credential provision admission unavailable'
        STAGE = 'runtime'
        runtime_fd = leases.enter_context(RuntimeLock(paths.state_dir, shared=True))
        if original is not None:
            STAGE = 'source'
            from playground_control_retained import retained_read
            from docassemble_executor.registry_builder import verify_retained
            from docassemble_executor.inventory import verify_environment
            STAGE = 'retained'
            retained = Path(os.environ['DA_DURABLE_WORK_STORE']) / original['published_bundle']['digest']
            verify_retained(retained, original['published_bundle']['digest'])
            STAGE = 'material'
            material = material_json(retained_read(retained, original['published_bundle']['digest'], 'installed-material.json', observation), observation)
            STAGE = 'verify'
            if observation is not None: observation.subcheck = 'runtime-material'
            assert verify_environment(paths.runtime_venv, original['receipt']['inventory'], material).ok, 'credential runtime material mismatch'
            payload = dict(payload, runtime_material=material)
        deadline = time.monotonic_ns() + int(CREDENTIAL_SECONDS * 1_000_000_000)
        STAGE = 'transport'
        raw = credential_input(payload, observation)
        producer._remaining(deadline)
        if observation is not None: observation.subcheck = None
        extra_fds = tuple(fd for fd in (traffic_fd, proof_lock_fd) if fd is not None)
        STAGE = 'spawn'
        child = guarded_popen([str(paths.runtime_venv / 'bin/python'), '-I', '-B',
                               str(producer.CODE / 'playground_control_credentials.py')], runtime_fd,
                              extra_fds=extra_fds,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              close_fds=True)
        accepted = False
        try:
            STAGE = 'transport'
            import selectors
            assert child.stdin is not None and child.stdout is not None
            os.set_blocking(child.stdin.fileno(), False); os.set_blocking(child.stdout.fileno(), False)
            chunks, size, sent = [], 0, 0
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdin, selectors.EVENT_WRITE, 'input')
                selector.register(child.stdout, selectors.EVENT_READ, 'output')
                while selector.get_map():
                    for key, _ in selector.select(producer._remaining(deadline)):
                        producer._remaining(deadline)
                        if key.data == 'input':
                            sent += os.write(key.fd, raw[sent:sent + 65536])
                            if sent == len(raw): selector.unregister(child.stdin); child.stdin.close()
                        else:
                            data = os.read(key.fd, min(65536, MAX_BYTES + 1 - size))
                            if not data: selector.unregister(child.stdout)
                            else:
                                chunks.append(data); size += len(data)
                                if size > MAX_BYTES and DIAGNOSTICS is not None:
                                    FAILURE = DIAGNOSTICS.unavailable(payload['action'])
                                assert size <= MAX_BYTES, 'credential output bound'
                code = child.wait(timeout=producer._remaining(deadline))
                if code != 0 and DIAGNOSTICS is not None:
                    FAILURE = DIAGNOSTICS.parse(b''.join(chunks), payload['action'], runtime_only=True)
                assert code == 0, 'credential helper refused'
            # A malformed result is never an accepted diagnostic or success.
            if DIAGNOSTICS is not None:
                FAILURE = DIAGNOSTICS.unavailable(payload['action'])
            value = producer.decode(b''.join(chunks))
            assert value == ({'provisioned': True} if provision else {'revoked': True, 'unlinked': True, 'credential_created': value.get('credential_created')}), 'credential response invalid'
            if not provision: assert type(value['credential_created']) is bool
            accepted = True
            FAILURE = None
            return value
        except (TimeoutError, subprocess.TimeoutExpired) as error:
            if DIAGNOSTICS is not None:
                FAILURE = DIAGNOSTICS.envelope(payload['action'], STAGE, DIAGNOSTICS.category(error))
            raise RuntimeError('credential helper timed out') from None
        finally:
            if not accepted or child.poll() is None:
                # Cancel via the guardian; never SIGKILL its exclusion owner.
                # It retains runtime/traffic descriptors until all work is reaped.
                child.terminate()
                try:
                    child.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    # Fail closed; guardian still owns exclusion even if the
                    # bounded parent wait cannot confirm all work has exited.
                    raise RuntimeError('credential cleanup process unavailable') from None
            for stream in (child.stdin, child.stdout):
                if stream is not None: stream.close()


def handle(payload, producer, resumption, paths, manifest):
    global STAGE
    STAGE = 'chain'
    binding = payload['binding']
    resumption.validate_binding(binding)
    preparation = producer.REPOSITORY / 'uv-experiment/preparation'
    action = payload['action']
    if action == 'inspect':
        assert set(payload) == {'action', 'binding'}
        return {'boot': current_boot(), 'producer_sources': manifest['producer_sources'], 'python': producer.PYTHON}
    if action == 'arm':
        # Once the fixed-code prerequisite is authenticated, consume the arm
        # attempt BEFORE boot/config/SQL/original-authority substantive preflight.
        with resumption.ControlResumptionArm(binding) as chain:
            assert set(payload) == {'action', 'binding', 'image_id', 'preboot'} and current_boot() == payload['preboot']
            from docassemble_executor.config import load_config, database_settings
            from sqlalchemy import create_engine
            from sqlalchemy.engine import URL
            from docassemble.base.managed_preparation import Preparation
            config = load_config(paths.config_file)
            db = database_settings(config)
            engine = create_engine(URL.create('postgresql+psycopg2', username=db.user, password=db.password, host=db.host, port=db.port, database=db.name))
            prefix = config.get('db', {}).get('table prefix') or ''
            try:
                authorization = chain.arm(engine, prefix, paths, Preparation(engine, lambda *_: False, prefix),
                    preparation=preparation, preboot=payload['preboot'], image_id=payload['image_id'], producer_sources=manifest['producer_sources'])
                assert current_boot() == payload['preboot']
                return {'authorization_sha256': producer.sha(producer.canonical(authorization)), 'nonce': authorization['nonce'], 'boot': authorization['preboot']}
            finally:
                engine.dispose()
    if action == 'event':
        assert set(payload) == {'action', 'binding'}
        try:
            with resumption.ControlResumptionChain(binding, wait_seconds=0.25) as chain:
                try:
                    authorization, event = resumption.read_authorized_event(chain, preparation)
                except FileNotFoundError as error:
                    # Authenticate existing authorization before treating only
                    # the producer's not-yet-published seal as pending.
                    if error.filename != 'resumption-event.json':
                        raise
                    return {'pending': True}
                assert event['boot'] == current_boot(), 'runner event boot changed'
                return {'boot': event['boot'], 'image_id': authorization['image_id'], 'binding': binding,
                        'nonce': authorization['nonce'], 'authorization_sha256': producer.sha(producer.canonical(authorization)),
                        'event_sha256': producer.sha(resumption.checked_read(chain.directory, 'resumption-event.json'))}
        except resumption.ResumptionLockBusy:
            return {'pending': True}
    if action in ('provision', 'revoke'):
        assert set(payload) == {'action', 'binding'}
        with resumption.ControlResumptionChain(binding) as chain:
            authorization = resumption._decode(resumption.checked_read(chain.directory, 'authorization.json'))
            resumption.validate_authorization(authorization, binding)
            digest = producer.sha(producer.canonical(authorization))
            assert authorization['producer_sources'] == manifest['producer_sources']
            STAGE = 'source'
            assert binding['source_sha256'] == resumption.source_sha256(preparation)
            STAGE = 'chain'
            assert authorization['checkpoint_sha256'] == chain.predecessor_hash
            assert authorization['proof_sha256'] == producer.sha(producer.canonical(chain.previous['proof']))
            started = resumption.checked_read(chain.directory, 'authorization.started')
            assert resumption._decode(started) == {'format': 1, 'binding': binding} and producer.sha(started) == authorization['started_sha256']
            assert resumption._decode(resumption.checked_read(chain.base_fd, 'armed.json')) == {'run_id': binding['run_id'], 'authorization_sha256': digest}
            actor = chain.previous['proof']['authority']['publication']['actor_id']
            assert actor == '1'
            if action == 'provision':
                now = time.monotonic_ns()
                credential = {'format': 1, 'binding': binding, 'authorization_sha256': digest, 'actor_id': actor,
                              'issued_ns': now, 'expires_ns': now + 600_000_000_000}
            else:
                try:
                    stored = resumption._decode(resumption.checked_read(chain.directory, 'terminal-credential.json'))
                except FileNotFoundError:
                    try:
                        context = resumption._decode(resumption.read_credential_context(chain.directory)[0])
                    except FileNotFoundError:
                        # Uncommitted initial publication: filename fields are
                        # untrusted routing hints until the guarded helper binds
                        # them to this authorization AND its actual namespace.
                        temporaries = resumption.credential_context_temporaries(chain.directory)
                        if not temporaries:
                            try:
                                os.stat('.terminal-credential-escrow', dir_fd=chain.directory, follow_symlinks=False)
                            except FileNotFoundError:
                                return {'revoked': True, 'unlinked': True, 'credential_created': False}
                            raise AssertionError('unissued escrow without context')
                        temporary = temporaries[0]
                        if temporary == '.terminal-credential-context':
                            context = resumption._decode(resumption.checked_read(chain.directory, temporary))
                            credential = context['credential']
                        else:
                            issued, expires, _ = temporary.removeprefix('.terminal-credential-context-').split('-')
                            credential = {'format': 1, 'binding': binding, 'authorization_sha256': digest, 'actor_id': actor,
                                          'issued_ns': int(issued), 'expires_ns': int(expires)}
                    else:
                        credential = context['credential']
                else:
                    # Expiry is a collector-use predicate, not a cleanup refusal.
                    credential = {key: value for key, value in stored.items() if key != 'api_key'}
                assert credential['binding'] == binding and credential['authorization_sha256'] == digest and credential['actor_id'] == actor
            original = chain.previous['proof']['authority']
            data = {'action': action, 'credential': credential, 'sources': manifest['producer_sources'],
                    'runtime_root': str(paths.runtime_venv), 'runtime_material': None}
            from playground_control_handoff import MaterialObservation
            observation = MaterialObservation(action, 'runner')
            try:
                return credential_call(paths, producer, data, provision=action == 'provision', original=original,
                                       proof_lock_fd=chain.lock, observation=observation)
            except Exception:
                if observation.subcheck is not None and STAGE in ('material', 'verify', 'transport'):
                    observation.write_failure(chain.directory)
                raise
    raise AssertionError('unsupported fixed runner operation')


def main():
    global DIAGNOSTICS, STAGE, ACTION, FAILURE
    DIAGNOSTICS, STAGE, ACTION, FAILURE = None, 'source', None, None
    assert os.geteuid() == 0
    source_loaders()
    from docassemble_executor import resumption_capture as producer
    from docassemble_executor.paths import ExecutorPaths
    raw = sys.stdin.buffer.read(MAX_BYTES + 1)
    assert len(raw) <= MAX_BYTES
    payload = producer.decode(raw)
    # Only a trusted requested fixed action can appear in a diagnostic.
    if type(payload) is dict and type(payload.get('action')) is str and payload['action'] in ('inspect', 'arm', 'event', 'provision', 'revoke'):
        ACTION = payload['action']
    manifest = producer.decode(producer.trusted_bytes(producer.CODE / 'build-sources.json', private=True))
    sources = verify_tooling(producer, manifest)
    # No new executable bootstrap trust: this code was checked with every other
    # fixed source. Earlier verification failures intentionally have no detail.
    import types
    DIAGNOSTICS = types.ModuleType('fixed_runner_diagnostics')
    exec(compile(sources['playground_control_diagnostics.py'], str(producer.CODE / 'playground_control_diagnostics.py'), 'exec', dont_inherit=True), DIAGNOSTICS.__dict__)
    resumption = dependencies(producer, sources)
    return producer.canonical(handle(payload, producer, resumption, ExecutorPaths.from_env(), manifest))


def entrypoint():
    # Suppress incidental import/config output at the descriptor, not just Python
    # print(). Only the unchanged success bytes or fixed failure envelope escape.
    output = os.dup(1)
    try:
        with open(os.devnull, 'wb') as sink:
            os.dup2(sink.fileno(), 1)
            os.dup2(sink.fileno(), 2)
        try:
            raw = main()
        except Exception as error:
            try:
                if DIAGNOSTICS is not None and ACTION is not None:
                    value = FAILURE if FAILURE is not None else DIAGNOSTICS.envelope(ACTION, STAGE, DIAGNOSTICS.category(error))
                    os.write(output, DIAGNOSTICS.canonical(value))
            except Exception:
                pass  # Diagnostic sink failure never changes the failed exit.
            return 1
        os.write(output, raw)
        return 0
    finally:
        os.close(output)


if __name__ == '__main__':
    try:
        raise SystemExit(entrypoint())
    except Exception:
        raise SystemExit(1) from None
