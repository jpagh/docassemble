"""Fixed root read-only event collector. Never publishes a seal or product state.

Fixed packaging includes authority/handoff/resumption dependencies; -I uses
installed tooling libraries, not a mounted workflow/PYTHONPATH callback. Native
fixtures exercise collect_event with only external SQL/HTTP/process boundaries.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from contextlib import contextmanager
import urllib.error
import urllib.request

MAX_BYTES = 2 * 1024 * 1024
INPUT_FIELDS = {'format', 'authorization', 'authorization_sha256', 'original', 'boot', 'session_id',
                'reconciliation', 'resumption', 'role_checks', 'schema', 'admission_identity', 'paths',
                'database', 'terminal_credential', 'prefix', 'port', 'started_ns', 'deadline_ns'}


class RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('collector redirect refused')


def database_url(data):
    """Construct in the child where SQLAlchemy is already loaded; never log it."""
    from sqlalchemy.engine import URL
    assert isinstance(data, dict)
    if set(data) == {'url'}:
        assert isinstance(data['url'], str) and 0 < len(data['url']) <= 16384
        from sqlalchemy.engine import make_url
        return make_url(data['url'])
    assert set(data) == {'host', 'port', 'user', 'password', 'name'}
    assert data['port'] is None or (type(data['port']) is int and 0 < data['port'] <= 65535)
    for name in ('host', 'user', 'password', 'name'):
        assert data[name] is None or isinstance(data[name], str) and len(data[name]) <= 4096
    return URL.create('postgresql+psycopg2', username=data['user'], password=data['password'],
                      host=data['host'], port=data['port'], database=data['name'])


def load_dependencies(fixed_raw):
    # Trusted fixed bytes, deliberately not the full proof/runner workflow.
    from docassemble_executor import resumption_capture as producer
    import types
    for name in ('playground_control_handoff', 'playground_control_audit', 'playground_control_authority', 'playground_control_resumption'):
        path = producer.CODE / (name + '.py')
        raw = fixed_raw[name + '.py']
        module = types.ModuleType(name)
        module.__file__ = str(path)
        sys.modules[name] = module
        exec(compile(raw, str(path), 'exec', dont_inherit=True), module.__dict__)
    return sys.modules['playground_control_authority'], sys.modules['playground_control_resumption']


@contextmanager
def projection_span(h):
    """Retain descriptor/path and byte identity across this short collection only."""
    opened = []
    def read(path, modes=(0o600,)):
        parent = h._open_directory(path.parent)
        fd = None
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
            before = h._metadata(fd, modes=modes)
            h._same_path(fd, parent, path.name)
            opened.append((path, parent, fd, before, modes))
            chunks, size = [], 0
            while raw := os.read(fd, min(65536, MAX_BYTES + 1 - size)):
                chunks.append(raw)
                size += len(raw)
                assert size <= MAX_BYTES
            assert size == before.st_size
            return b''.join(chunks), before
        except BaseException:
            if not any(item[2] == fd for item in opened):
                if fd is not None:
                    os.close(fd)
                os.close(parent)
            raise
    try:
        yield read
        for path, parent, fd, before, modes in opened:
            after = h._metadata(fd, modes=modes)
            assert (before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            current = h._open_directory(path.parent)
            try:
                assert (os.fstat(current).st_dev, os.fstat(current).st_ino) == (os.fstat(parent).st_dev, os.fstat(parent).st_ino)
                h._same_path(fd, current, path.name)
            finally:
                os.close(current)
    finally:
        for _, parent, fd, _, _ in opened:
            os.close(fd)
            os.close(parent)


def observe_parent_boot(expected):
    from docassemble_executor.resumption_authorization import validate_boot_identity
    namespace = os.stat('/proc/1/ns/pid')
    fields = Path('/proc/1/stat').read_text().rsplit(')', 1)[-1].split()
    command_raw = Path('/proc/1/cmdline').read_bytes()
    from docassemble_executor.resumption_sources import validate_boot_command, decode_boot_command
    validate_boot_command(decode_boot_command(command_raw), os.readlink('/proc/1/exe'))
    boot = dict(expected, kernel_boot_id=Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
                pid_namespace={'device': namespace.st_dev, 'inode': namespace.st_ino},
                pid1_start_tick=fields[19], executable=os.readlink('/proc/1/exe'))
    validate_boot_identity(boot)
    assert boot == expected
    return boot


def collect_event(payload, authority, resumption):
    """Capture one SQL-bracketed event; supersession fails, never retry to host 3."""
    from sqlalchemy import create_engine
    from sqlalchemy.pool import NullPool
    h = resumption
    assert set(payload) == INPUT_FIELDS and type(payload['format']) is int and payload['format'] == 1
    authorization = payload['authorization']
    h.validate_authorization(authorization, authorization['binding'])
    assert payload['authorization_sha256'] == h.sha(h.canonical(authorization))
    h.validate_boot_identity(payload['boot'])
    h._hex(payload['session_id'], 32)
    start, deadline = payload['started_ns'], payload['deadline_ns']
    assert type(start) is int and type(deadline) is int and 0 < deadline - start <= 5_000_000_000
    def remaining():
        seconds = (deadline - time.monotonic_ns()) / 1_000_000_000
        assert seconds > 0, 'collector deadline'
        return seconds
    assert set(payload['paths']) == {'state_dir', 'run_dir', 'status_file', 'journal_file', 'applied_file'}
    paths = SimpleNamespace(**{key: Path(value) for key, value in payload['paths'].items()})
    assert all(path.is_absolute() and '..' not in path.parts for path in vars(paths).values())
    assert type(payload['port']) is int and 0 < payload['port'] <= 65535
    from docassemble_executor.resumption_authorization import validate_terminal_credential
    credential = payload['terminal_credential']
    validate_terminal_credential(credential, authorization, payload['authorization_sha256'],
                                 payload['original'], time.monotonic_ns())
    from urllib.parse import quote
    terminal_path = '/api/package_update_status?request_id=' + quote(payload['original']['applied']['request_id'], safe='')
    # No proxy or redirect can forward this header away from the fixed endpoint.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), RefuseRedirect())
    def http(path):
        headers = {}
        if path == terminal_path:
            validate_terminal_credential(credential, authorization, payload['authorization_sha256'],
                                         payload['original'], time.monotonic_ns())
            headers['X-API-Key'] = credential['api_key']
        request = urllib.request.Request('http://127.0.0.1:' + str(payload['port']) + path, headers=headers)
        try:
            response = opener.open(request, timeout=remaining())
        except urllib.error.HTTPError as error:
            response = error
        with response:
            body = response.read(MAX_BYTES + 1)
            assert len(body) <= MAX_BYTES
            remaining()
            return response.code, body
    # New process and fresh NullPool reader; never inherit a boot SQL connection.
    url = database_url(payload['database'])
    engine = create_engine(url, poolclass=NullPool, connect_args=(
        {'connect_timeout': max(1, min(5, int(remaining())))} if url.get_backend_name() == 'postgresql' else {}))
    try:
        with projection_span(h) as read:
            return _collect_span(payload, authority, resumption, paths, engine, read, http, remaining)
    finally:
        engine.dispose()


def _collect_span(payload, authority, h, paths, engine, read, http, remaining):
    from playground_control_audit import audit_span
    from docassemble.base.managed_preparation import Preparation
    from docassemble_executor.roles import process_identities
    start = payload['started_ns']
    authorization = payload['authorization']
    service = Preparation(engine, lambda *_: False, payload['prefix'])
    def sql():
        return authority.read_control_capture(engine, payload['prefix'], service,
            payload['original']['applied']['request_id'], timeout_ms=max(1, min(5000, int(remaining() * 1000))))
    # Descriptor-bound projections stay open only inside this span. Reopening
    # at close detects path replacement and changed bytes, including admission.
    inputs = {key: read(path)[0] for key, path in {
        'journal': paths.journal_file, 'applied': paths.applied_file,
        'reported': paths.state_dir / 'publication-reported.json',
        'installation_host': paths.state_dir / 'installation-host.json'}.items()}
    local_raw = read(paths.status_file, (0o644,))[0]
    admission_path = paths.state_dir / 'admission.json'
    admission_raw, admission_info = read(admission_path, (0o644,))
    identity = {'device': admission_info.st_dev, 'inode': admission_info.st_ino}
    assert identity == payload['admission_identity']
    _, ready = read(paths.run_dir / 'ready', (0o600, 0o644))
    import stat
    assert stat.S_ISREG(ready.st_mode) and ready.st_uid == 0 and ready.st_nlink == 1
    boot = observe_parent_boot(payload['boot'])
    roles = process_identities(paths)
    first, first_hosts = sql()
    status_code, status_raw = http('/status.json')
    assert status_code == 200
    ready_code, ready_raw = http('/health_check?ready=1')
    from urllib.parse import quote
    terminal_code, terminal_raw = http('/api/package_update_status?request_id=' + quote(payload['original']['applied']['request_id'], safe=''))
    with audit_span(authority.AUDIT) as audit:
        second, second_hosts = sql()
        h.validate_coherent_control_window(first, first_hosts, second, second_hosts)
        current = authority.validate_captured_control_graph(first, payload['original']['applied'],
            journal_raw=inputs['journal'], applied_raw=inputs['applied'], audit_raw=audit,
            expected_audit=payload['original']['managed_audit_sha256'], restart=True)
        assert h.read_local_inputs(paths) == inputs
        assert h.private_read(paths.status_file, modes=(0o644,)) == local_raw
        assert h.private_read(admission_path, modes=(0o644,)) == admission_raw
        after = admission_path.stat(follow_symlinks=False)
        assert (after.st_dev, after.st_ino) == (admission_info.st_dev, admission_info.st_ino)
        assert process_identities(paths) == roles
        ready_after = (paths.run_dir / 'ready').stat(follow_symlinks=False)
        assert (ready.st_dev, ready.st_ino, ready.st_mtime_ns, ready.st_ctime_ns) == (
            ready_after.st_dev, ready_after.st_ino, ready_after.st_mtime_ns, ready_after.st_ctime_ns)
        assert observe_parent_boot(payload['boot']) == boot
        remaining()
        event = {'authority': current, 'host_observations': first_hosts,
                 'local_status': authority.captured_json(local_raw), 'http_status': authority.captured_json(status_raw),
                 'terminal_api': {'code': terminal_code, 'status': authority.captured_json(terminal_raw)},
                 'admission': authority.captured_json(admission_raw), 'admission_identity': identity,
                 'ready': True, 'ready_http': {'code': ready_code, 'body': ready_raw.decode()},
                 'role_processes': roles, 'local_inputs_sha256': {key: h.sha(value) for key, value in inputs.items()},
                 'boot': boot, 'reconciliation': payload['reconciliation'], 'resumption': payload['resumption'],
                 'role_checks': payload['role_checks'], 'schema': payload['schema'],
                 'nonce': authorization['nonce'], 'session_id': payload['session_id'],
                 'collection': {'started_ns': start, 'finished_ns': time.monotonic_ns()}}
        h.validate_resumption_event(event, payload['original'], authorization, audit)
        remaining()
        output = {'format': 1, 'authorization_sha256': payload['authorization_sha256'],
                  'session_id': payload['session_id'], 'event': event, 'audit_hex': audit.hex()}
        output_raw = h.canonical(output)
        assert len(output_raw) <= MAX_BYTES
        assert payload['terminal_credential']['api_key'].encode() not in output_raw
        return output


def main():
    # Parent enforces import/startup/IO/cleanup deadline, not just this child loop.
    raw = sys.stdin.buffer.read(MAX_BYTES + 1)
    assert len(raw) <= MAX_BYTES
    from docassemble_executor.resumption_capture import decode, canonical
    payload = decode(raw)
    from docassemble_executor import resumption_capture as producer
    from docassemble_executor.resumption_authorization import validate_authorization
    validate_authorization(payload['authorization'], payload['authorization']['binding'])
    fixed_raw = producer.checked_fixed_sources(payload['authorization'])
    authority, resumption = load_dependencies(fixed_raw)
    result = collect_event(payload, authority, resumption)
    sys.stdout.buffer.write(canonical(result))
    sys.stdout.buffer.flush()


if __name__ == '__main__':
    try:
        main()
    except Exception:
        raise SystemExit(1) from None
