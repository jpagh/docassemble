"""Fixed proof-only runtime API credential operation; never application startup.

Exact hash-bound API bodies/decorators and their genuine globals execute against
real configured Redis and environment-first SQL serialization. Root is trusted;
this is not a privilege sandbox. Parent retains RuntimeLock across this process.
Provision requires consumer admission; cleanup is the narrowly approved exception.
"""
import ast
from contextlib import contextmanager
import stat
import hashlib
import json
import os
from pathlib import Path
import sys
import time

CODE = Path('/opt/docassemble-control-resumption')
BASE = Path('/tmp/playground-control-proof')
MAX_BYTES = 2 * 1024 * 1024
# Bootstrap only: agree with the authenticated handoff policy before imports.
MAX_CREDENTIAL_INPUT_BYTES = 10 * 1024 * 1024
API = 'docassemble_webapp/docassemble/webapp/api/helpers.py'
CRYPTO = 'docassemble_webapp/docassemble/webapp/utils/api_key.py'
FUNCTIONS = {'add_api_key': '(user_id, name, method, allowed, permissions=None)',
             'delete_api_key': '(user_id, api_key)', 'api_key_exists': '(user_id, api_key)',
             'get_api_info': '(user_id, name=None, api_key=None)'}
DIAGNOSTICS = None
STAGE = 'source-loader'
ACTION = None


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def checked(path, expected):
    assert not path.is_symlink() and path.is_file() and path.stat().st_uid == 0
    raw = path.read_bytes()
    assert len(raw) <= MAX_BYTES and hashlib.sha256(raw).hexdigest() == expected
    return raw


def api_functions(api_raw, crypto_raw, namespace):
    """Keep exact signatures/decorators/globals; no import of server/startup/helpers."""
    import inspect
    selections = ((api_raw, API, FUNCTIONS), (crypto_raw, CRYPTO, {'encrypt_api_key': '(key, secret_key)'}))
    for raw, filename, signatures in selections:
        nodes = [node for node in ast.parse(raw).body if isinstance(node, ast.FunctionDef) and node.name in signatures]
        assert {node.name for node in nodes} == set(signatures)
        for node in nodes:
            decorators = [ast.unparse(item) for item in node.decorator_list]
            assert decorators == (['serialized_api_key_writer'] if node.name in ('add_api_key', 'delete_api_key') else [])
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(CODE / 'sources' / filename), 'exec', dont_inherit=True), namespace)
        for name, signature in signatures.items():
            assert str(inspect.signature(namespace[name])) == signature, 'API signature drift'
    return namespace


def identity_value(value):
    """Typed canonical private input: never repr(), coercion or omitted callbacks."""
    import math
    if value is None or type(value) in (str, bool, int): return [type(value).__name__, value]
    if type(value) is float:
        assert math.isfinite(value), 'nonfinite authority context'
        return ['float', value]
    if type(value) is bytes: return ['bytes', value.hex()]
    if type(value) in (list, tuple): return [type(value).__name__, [identity_value(item) for item in value]]
    if type(value) is dict:
        assert all(type(key) is str for key in value), 'authority context key type'
        return ['dict', {key: identity_value(item) for key, item in value.items()}]
    raise AssertionError('unsupported authority context value')


def fingerprint(domain, value):
    return hashlib.sha256(b'docassemble-resumption-credential-context-v1\0' + domain.encode('ascii') + b'\0' + canonical(identity_value(value))).hexdigest()


def redis_identity(client):
    """Supported source-constructed pinned Redis pool; no connect or DNS lookup.

    Instantiate its supported connection to obtain effective port/db/credentials,
    not URI guesses. Transport TLS options use that constructor's declarations.
    Retry/parser internals are not credential namespace; providers/redirectors are
    refused. Arbitrary client/pool subclasses or callbacks are not supported.
    """
    import inspect
    import redis
    from redis.connection import Connection, SSLConnection, UnixDomainSocketConnection
    assert type(client) is redis.Redis and type(client.connection_pool) is redis.ConnectionPool, 'unsupported Redis authority client'
    pool = client.connection_pool
    cls = pool.connection_class
    assert cls in (Connection, SSLConnection, UnixDomainSocketConnection), 'unsupported Redis authority transport'
    kwargs = pool.connection_kwargs
    assert type(kwargs) is dict
    for name in ('credential_provider', 'redis_connect_func', 'connection_pool', 'host_provider', 'address_remap'):
        assert kwargs.get(name) is None, 'unsupported Redis authority provider'
    assert not any(callable(value) and name != 'parser_class' for name, value in kwargs.items()), 'unsupported Redis authority callback'
    if 'parser_class' in kwargs:
        from redis.connection import DefaultParser
        assert kwargs['parser_class'] is DefaultParser, 'unsupported Redis authority parser'
    connection = cls(**kwargs)  # constructor only; never connect/get_connection
    assert type(connection.db) is int and connection.db >= 0, 'Redis database identity type'
    assert type(kwargs['db']) is int, 'Redis database selection type'
    result = {'client': type(client).__module__ + '.' + type(client).__qualname__,
              'pool': type(pool).__module__ + '.' + type(pool).__qualname__,
              'transport': cls.__module__ + '.' + cls.__qualname__,
              'db': connection.db, 'username': connection.username, 'password': connection.password}
    if cls is UnixDomainSocketConnection:
        result['path'] = connection.path
        assert type(connection.path) is str and Path(connection.path).is_absolute()
    else:
        assert type(connection.host) is str and connection.host and type(connection.port) is int and 0 < connection.port < 65536
        assert type(kwargs['port']) in (str, int) and type(kwargs['port']) is not bool
        result.update(host=connection.host.lower(), port=connection.port)
    if cls is SSLConnection:
        tls = {}
        for name, parameter in inspect.signature(cls.__init__).parameters.items():
            if name.startswith('ssl_'):
                assert parameter.default is not inspect.Parameter.empty
                tls[name] = kwargs.get(name, parameter.default)
        assert {name for name in kwargs if name.startswith('ssl_')} <= set(tls), 'unrepresented Redis TLS setting'
        # Files can change in place without changing their configured path.
        for name in ('ssl_ca_certs', 'ssl_certfile', 'ssl_keyfile'):
            if tls.get(name) is not None:
                path = Path(tls[name])
                assert path.is_absolute() and not path.is_symlink()
                tls[name] = {'path': str(path), 'sha256': hashlib.sha256(path.read_bytes()).hexdigest()}
        result['tls'] = tls
    identity_value(result)
    return result


def sql_identity(engine, prefix, construction):
    """Supported SQLAlchemy default creator's actual DBAPI args, without opening SQL.

    This is the fixed helper's construction contract, not arbitrary-engine
    attestation. Custom creator/do_connect/engine_connect and foreign pool
    connection callbacks are refused instead of silently hashing URL alone.
    """
    import types
    from sqlalchemy.engine import make_url
    from sqlalchemy.util import immutabledict
    creator = engine.pool._creator
    assert isinstance(creator, types.FunctionType) and creator.__module__ == 'sqlalchemy.engine.create' and creator.__qualname__ == 'create_engine.<locals>.connect', 'unsupported SQL authority creator'
    cells = dict(zip(creator.__code__.co_freevars, (cell.cell_contents for cell in creator.__closure__ or ())))
    # Known stock representations only: 2.0.43's mutable assembly and 2.0.51's
    # immutable params. The latter's cargs_tup can actually be a dialect list.
    if set(cells) == {'cargs', 'cparams', 'dialect'}:
        assert type(cells['cargs']) is list and type(cells['cparams']) is dict, 'unsupported SQL creator containers'
        cargs, cparams = list(cells['cargs']), dict(cells['cparams'])
    elif set(cells) == {'cargs_tup', 'cparams', 'dialect'}:
        assert type(cells['cargs_tup']) in (list, tuple) and type(cells['cparams']) is immutabledict, 'unsupported SQL creator containers'
        cargs, cparams = list(cells['cargs_tup']), dict(cells['cparams'])
    else:
        raise AssertionError('unsupported SQL creator bindings')
    assert cells['dialect'] is engine.dialect, 'unsupported SQL creator bindings'
    identity_value(cargs)
    identity_value(cparams)
    assert not list(engine.dialect.dispatch.do_connect) and not list(engine.dispatch.engine_connect), 'unsupported SQL authority connection hook'
    assert all(getattr(callback, '__module__', '').startswith('sqlalchemy.') for callback in engine.pool.dispatch.connect), 'unsupported SQL pool connection hook'
    assert type(construction) is dict and set(construction) == {'url', 'connect_args'}
    assert make_url(construction['url']) == engine.url, 'SQL construction target mismatch'
    assert type(prefix) is str
    url = engine.url
    result = {'url': {'drivername': url.drivername, 'username': url.username, 'password': url.password,
                      'host': url.host.lower() if url.host else url.host, 'port': url.port,
                      'database': url.database, 'query': dict(url.query)},
              'construction': construction, 'dbapi_args': cargs, 'dbapi_kwargs': cparams,
              'table_prefix': prefix, 'dialect': type(engine.dialect).__module__ + '.' + type(engine.dialect).__qualname__,
              'driver': engine.dialect.dbapi.__name__, 'pool': type(engine.pool).__module__ + '.' + type(engine.pool).__qualname__}
    if engine.dialect.name == 'postgresql':
        # Libpq ambient selectors are part of effective default construction.
        # Service files introduce unrepresented indirection and are unsupported.
        ambient = {name: value for name, value in os.environ.items() if name.startswith('PG')}
        assert not any(ambient.get(name) for name in ('PGSERVICE', 'PGSERVICEFILE')) and not cparams.get('service'), 'unsupported SQL authority service indirection'
        result['libpq_environment'] = ambient
        result['effective_uid'] = os.geteuid()
    tls_files = {}
    for name in ('sslcert', 'sslkey', 'sslrootcert'):
        value = cparams.get(name)
        if value is not None:
            path = Path(value)
            assert path.is_absolute() and not path.is_symlink(), 'unsupported SQL TLS file'
            tls_files[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    result['tls_files_sha256'] = tls_files
    identity_value(result)
    return result


def authentication_context(credential, api):
    global STAGE
    STAGE = 'authentication-context'
    secret = api['current_app'].secret_key
    assert type(secret) is str and secret, 'unsupported API hashing secret'
    # Actual encrypt_api_key accepts text and encodes UTF8, without coercion.
    secret_bytes = secret.encode('utf-8')
    secret_digest = fingerprint('hashing-secret', secret_bytes)
    STAGE = 'redis-identity'
    redis_digest = fingerprint('redis', redis_identity(api['r']))
    STAGE = 'sql-identity'
    sql_digest = fingerprint('sql', sql_identity(api['sql_engine'], api['sql_prefix'], api['sql_construction']))
    return {'format': 1, 'binding': credential['binding'], 'authorization_sha256': credential['authorization_sha256'],
            'hashing_secret_sha256': secret_digest, 'redis_sha256': redis_digest, 'sql_sha256': sql_digest}


def discard_context_temporary(directory, h, value, *, previous=None):
    """Cleanup only: fully compare before removing this authenticated publication.

    The exact digest-bound name identifies our protocol inside the trusted-root
    directory; a partial prefix is not arbitrary-content authentication. Legacy
    fixed names have no such binding and require a complete exact record.
    """
    raw = canonical(value)
    for temporary in h.credential_context_temporaries(directory):
        observed = h.checked_read(directory, temporary)
        if temporary == '.terminal-credential-context':
            assert observed == raw or previous is not None and observed == canonical(previous), 'unauthenticated legacy context temporary'
        else:
            assert temporary == h.credential_context_temporary(value) and raw.startswith(observed), 'foreign credential context temporary'
        assert h.checked_read(directory, temporary) == observed
        os.unlink(temporary, dir_fd=directory)
        os.fsync(directory)
        try:
            os.stat(temporary, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        raise AssertionError('credential context temporary unlink not confirmed')


def publish_context(directory, h, value, *, replace=False, previous=None, recover_initial=False):
    name, temporary = 'terminal-credential-context.json', h.credential_context_temporary(value)
    raw = canonical(value)
    if recover_initial:
        # Complete only these original no-key-issued bytes. Keeping the protocol
        # inode/name until hard-link commit preserves the one-shot attempt across
        # another cleanup crash, without invoking the credential generator.
        assert not replace and value['revoked'] is False and value['credential_sha256'] is None
        names = h.credential_context_temporaries(directory)
        assert len(names) == 1
        temporary = names[0]
        observed = h.checked_read(directory, temporary)
        assert (temporary == h.credential_context_temporary(value) and raw.startswith(observed)
                or temporary == '.terminal-credential-context' and observed == raw), 'foreign initial credential context temporary'
        fd = os.open(temporary, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        try:
            h._metadata(fd); h._same_path(fd, directory, temporary)
            assert h.checked_read(directory, temporary) == observed
        except BaseException:
            os.close(fd)
            raise
    else:
        if replace:
            discard_context_temporary(directory, h, value, previous=previous)
        else:
            assert not h.credential_context_temporaries(directory), 'credential context already attempted'
            try:
                os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                raise FileExistsError('credential context already committed')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    with os.fdopen(fd, 'wb') as output:
        output.write(raw); output.flush(); os.fsync(output.fileno())
    assert h.checked_read(directory, temporary) == raw
    if replace:
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    else:
        os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        os.unlink(temporary, dir_fd=directory)
    os.fsync(directory)
    assert h.checked_read(directory, name) == raw


def operate(payload, h, api):
    global STAGE
    STAGE = 'operation'
    assert set(payload) == {'action', 'credential', 'sources', 'runtime_root', 'runtime_material'} and payload['action'] in ('provision', 'revoke')
    credential = payload['credential']
    assert set(credential) == {'format', 'binding', 'authorization_sha256', 'actor_id', 'issued_ns', 'expires_ns'}
    assert credential['format'] == 1 and type(credential['format']) is int and credential['actor_id'] == '1'
    h.validate_binding(credential['binding'])
    assert len(credential['authorization_sha256']) == 64
    issued, expires = credential['issued_ns'], credential['expires_ns']
    assert type(issued) is int and type(expires) is int and 0 < issued < expires <= issued + 600_000_000_000
    run_id = credential['binding']['run_id']
    directory = h._open_directory(BASE / run_id)
    h._metadata(directory, directory=True)
    name = 'resumption-' + run_id
    contract = {'name': name, 'method': 'ip', 'constraints': ['127.0.0.1'], 'permissions': ['read_packages']}
    def stored_info(key):
        # Unlike get_api_info's malformed-row suppression, existence and the
        # exact encrypted record are read directly using the supported crypto.
        address = 'da:apikey:userid:1:key:' + api['encrypt_api_key'](key, api['current_app'].secret_key) + ':info'
        raw = api['r'].get(address)
        if raw is None:
            assert api['api_key_exists'](1, key) is False
            return None
        info = json.loads(raw)
        assert isinstance(info, dict)
        return info
    try:
        context = authentication_context(credential, api)
        if payload['action'] == 'provision':
            STAGE = 'issuance'
            assert issued <= time.monotonic_ns() < expires
            STAGE = 'context-publication'
            publish_context(directory, h, {'context': context, 'credential': credential, 'revoked': False, 'credential_sha256': None})
            STAGE = 'operation'
            real_random = api['random_alphanumeric']
            generated = []
            def escrow(length):
                assert length == 32 and not generated, 'unexpected API candidate retry'
                key = real_random(length)
                assert isinstance(key, str) and len(key) == 32 and key.isascii() and key.isalnum()
                generated.append(key)
                # One exclusive durable transport record BEFORE Redis writes.
                value = dict(credential, api_key=key)
                temporary = '.terminal-credential-escrow'
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
                with os.fdopen(fd, 'wb') as output:
                    output.write(canonical(value)); output.flush(); os.fsync(output.fileno())
                os.link(temporary, 'terminal-credential.json', src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                os.unlink(temporary, dir_fd=directory)
                os.fsync(directory)
                assert h.checked_read(directory, 'terminal-credential.json') == canonical(value)
                return key
            api['random_alphanumeric'] = escrow
            try:
                key = api['add_api_key'](1, name, 'ip', ['127.0.0.1'], permissions=['read_packages'])
                assert len(generated) == 1 and key == generated[0]
                info = stored_info(key)
                assert info == dict(contract, last_four=key[-4:]), 'credential stored contract mismatch'
                assert api['api_key_exists'](1, key) is True
                observed = api['get_api_info'](1, api_key=key)
                assert all(observed[field] == value for field, value in contract.items())
            finally:
                api['random_alphanumeric'] = real_random
        else:
            STAGE = 'operation'
            try:
                saved_raw, alias = h.read_credential_context(directory)
            except FileNotFoundError:
                # Context must be durably committed before escrow generation or
                # the API writer. An authenticated uncommitted initial prefix
                # therefore proves no key was issued, not Redis revocation.
                initial = {'context': context, 'credential': credential, 'revoked': False, 'credential_sha256': None}
                if not h.credential_context_temporaries(directory):
                    raise
                try:
                    os.stat('terminal-credential.json', dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise AssertionError('credential context missing with escrow')
                try:
                    os.stat('.terminal-credential-escrow', dir_fd=directory, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise AssertionError('credential context missing with temporary escrow')
                publish_context(directory, h, initial, recover_initial=True)
                saved_raw, alias = h.read_credential_context(directory)
            saved = h._decode(saved_raw)
            assert set(saved) == {'context', 'credential', 'revoked', 'credential_sha256'} and type(saved['revoked']) is bool, 'credential context record invalid'
            assert saved['context'] == context and saved['credential'] == credential, 'credential authority context changed'
            import re
            assert saved['credential_sha256'] is None or type(saved['credential_sha256']) is str and re.fullmatch('[0-9a-f]{64}', saved['credential_sha256']), 'credential context digest invalid'
            assert saved['revoked'] or saved['credential_sha256'] is None, 'credential context phase invalid'
            if alias is not None:
                assert h.read_credential_context(directory) == (saved_raw, alias)
                os.unlink(alias, dir_fd=directory)
                os.fsync(directory)
                assert h.checked_read(directory, 'terminal-credential-context.json') == saved_raw
            os.fsync(directory)
            try:
                raw = h.checked_read(directory, 'terminal-credential.json')
            except FileNotFoundError:
                # Escrow is durably published before a candidate reaches Redis.
                # After a verified deletion, this durable tombstone authenticates
                # idempotent recovery across the credential-unlink crash window.
                if not saved['revoked']:
                    assert saved['credential_sha256'] is None
                    publish_context(directory, h, dict(saved, revoked=True), replace=True, previous=saved)
                else:
                    discard_context_temporary(directory, h, saved)
                try:
                    h.checked_read(directory, '.terminal-credential-escrow')
                except FileNotFoundError:
                    pass
                else:
                    os.unlink('.terminal-credential-escrow', dir_fd=directory)
                    os.fsync(directory)
                return {'revoked': True, 'unlinked': True, 'credential_created': saved['credential_sha256'] is not None}
            value = h._decode(raw)
            assert {field: value[field] for field in credential} == credential and set(value) == set(credential) | {'api_key'}
            key = value['api_key']
            assert isinstance(key, str) and len(key) == 32 and key.isascii() and key.isalnum()
            info = stored_info(key)
            if info is not None:
                # Never blindly revoke a collided/foreign candidate.
                assert info == dict(contract, last_four=key[-4:]), 'credential metadata changed'
                api['delete_api_key'](1, key)
            assert stored_info(key) is None, 'credential revocation not confirmed'
            assert h.checked_read(directory, 'terminal-credential.json') == raw
            if saved['revoked']:
                assert saved['credential_sha256'] == hashlib.sha256(raw).hexdigest(), 'revoked credential changed'
                discard_context_temporary(directory, h, saved)
            else:
                publish_context(directory, h, dict(saved, revoked=True, credential_sha256=hashlib.sha256(raw).hexdigest()), replace=True, previous=saved)
            os.unlink('terminal-credential.json', dir_fd=directory)
            os.fsync(directory)
            try:
                os.stat('terminal-credential.json', dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return {'revoked': True, 'unlinked': True, 'credential_created': True}
            raise AssertionError('credential unlink not confirmed')
        return {'provisioned': True}
    finally:
        os.close(directory)


def runtime_source_loaders(root, material):
    """Only firstparty imports; thirdparty remains the pinned verified image."""
    import importlib.machinery
    runtime = Path(root).resolve()
    assert Path(sys.prefix).resolve() == runtime, 'runtime interpreter origin mismatch'
    assert isinstance(material, dict)
    original = importlib.machinery.SourceFileLoader.get_code
    origins = {}
    def get_code(loader, fullname):
        if not fullname.startswith('docassemble.'):
            return original(loader, fullname)
        path = Path(loader.get_filename(fullname))
        assert path.resolve().is_relative_to(runtime) and path.suffix == '.py', 'runtime firstparty origin mismatch'
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        name = path.resolve().relative_to(runtime).as_posix()
        expected = material[name]
        assert digest in (expected if isinstance(expected, list) else [expected]), 'runtime firstparty source mismatch'
        origins[fullname] = {'origin': str(path), 'sha256': digest}
        return compile(raw, str(path), 'exec', dont_inherit=True)
    importlib.machinery.SourceFileLoader.get_code = get_code
    return origins


@contextmanager
def descriptor_config(h):
    """Genuine config loader on retained read-only bytes; never default creation.

    Loader uses filename only for read/error reporting and in-memory config-file
    identity, not include resolution. Its valid-file path performs no file writes.
    """
    global STAGE
    STAGE = 'config'
    path = Path(os.environ.get('DA_CONFIG_FILE', '/usr/share/docassemble/config/config.yml'))
    parent = h._open_directory(path.parent)
    fd = None
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        before = os.fstat(fd)
        assert stat.S_ISREG(before.st_mode) and before.st_nlink == 1 and before.st_size <= MAX_BYTES
        assert not os.get_inheritable(fd)
        h._same_path(fd, parent, path.name)
        from docassemble.base import config
        config.load(filename='/proc/self/fd/' + str(fd))
        config.daconfig['config file'] = str(path)
        yield config.daconfig
        STAGE = 'config'
        after = os.fstat(fd)
        assert (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        current = h._open_directory(path.parent)
        try:
            assert (os.fstat(current).st_dev, os.fstat(current).st_ino) == (os.fstat(parent).st_dev, os.fstat(parent).st_ino)
            h._same_path(fd, current, path.name)
        finally:
            os.close(current)
    finally:
        if fd is not None: os.close(fd)
        os.close(parent)


def diagnostic_source(h, expected):
    """New diagnostic code uses existing no-follow reader plus root metadata."""
    path = CODE / 'playground_control_diagnostics.py'
    parent = h._open_directory(CODE)
    fd = None
    try:
        info = os.fstat(parent)
        assert info.st_uid == 0 and not info.st_mode & 0o022
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        before = os.fstat(fd)
        assert before.st_uid == 0 and not before.st_mode & 0o022
        h._source_metadata(fd)
        raw = h.read_source_bytes(path)
        after = os.fstat(fd)
        assert (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        h._same_path(fd, parent, path.name)
        assert len(raw) == after.st_size and hashlib.sha256(raw).hexdigest() == expected
        return raw
    finally:
        if fd is not None: os.close(fd)
        os.close(parent)


def main():
    global DIAGNOSTICS, STAGE, ACTION
    DIAGNOSTICS, STAGE, ACTION = None, 'source-loader', None
    assert os.geteuid() == 0
    raw = sys.stdin.buffer.read(MAX_CREDENTIAL_INPUT_BYTES + 1)
    assert len(raw) <= MAX_CREDENTIAL_INPUT_BYTES
    payload = json.loads(raw)
    assert type(payload) is dict and canonical(payload) == raw
    # Before loading any payload-selected executable source, the envelope must
    # still fit the original proof/source bound. No material capacity borrowing.
    residual = dict(payload, runtime_material=None)
    size = 0
    for chunk in json.JSONEncoder(sort_keys=True, separators=(',', ':'), allow_nan=False).iterencode(residual):
        size += len(chunk.encode())
        assert size <= MAX_BYTES, 'credential envelope exceeds bound'
    del residual
    if type(payload) is dict and type(payload.get('action')) is str and payload['action'] in ('provision', 'revoke'):
        ACTION = payload['action']
    sources = payload['sources']
    import types
    h = types.ModuleType('fixed_credential_handoff')
    source = checked(CODE / 'playground_control_handoff.py', sources['uv-experiment/preparation/playground_control_handoff.py'])
    exec(compile(source, str(CODE / 'playground_control_handoff.py'), 'exec', dont_inherit=True), h.__dict__)
    assert h.MAX_BYTES == MAX_BYTES and h.MAX_CREDENTIAL_INPUT_BYTES == MAX_CREDENTIAL_INPUT_BYTES
    h.credential_envelope_size(payload)
    h.validate_material(payload['runtime_material'])
    del raw
    # Parent has already authenticated the fixed source map and child payload.
    # Missing/tampered diagnostic code fails without executing its contents.
    source = diagnostic_source(h, sources['uv-experiment/preparation/playground_control_diagnostics.py'])
    DIAGNOSTICS = types.ModuleType('fixed_credential_diagnostics')
    exec(compile(source, str(CODE / 'playground_control_diagnostics.py'), 'exec', dont_inherit=True), DIAGNOSTICS.__dict__)
    STAGE = 'source-loader'
    runtime_origins = runtime_source_loaders(payload['runtime_root'], payload['runtime_material'])
    STAGE = 'config'
    with descriptor_config(h):
        result = configured_operation(payload, h, sources, runtime_origins)
    return canonical(result)


def configured_operation(payload, h, sources, runtime_origins):
    # These imports initialize configuration/SQL extension objects only, not
    # app_initialize/init_app/server/startup, preloads, schema or installation.
    global STAGE
    STAGE = 'import-flask'
    from flask import Flask, current_app
    STAGE = 'import-config'
    from docassemble.webapp.config import daconfig
    STAGE = 'import-extensions'
    from docassemble.webapp.extensions import db
    STAGE = 'import-database'
    from docassemble.webapp.database import alchemy_connect_string, alchemy_connect_args, dbtableprefix
    STAGE = 'import-redis'
    from docassemble.webapp.daredis import r
    STAGE = 'import-writer'
    from docassemble.webapp.utils.managed_api_keys import serialized_api_key_writer
    # Fix the writer's declarative import closure before either cleanup path.
    # runtime_source_loaders verifies these sources; no writer/transaction here.
    STAGE = 'import-users'
    import docassemble.webapp.users.managed  # noqa: F401
    STAGE = 'import-key'
    from docassemble.base.generate_key import random_alphanumeric
    STAGE = 'import-thread'
    from docassemble.base.thread_context import this_thread
    STAGE = 'import-logger'
    from docassemble.webapp.utils.logger import logmessage
    import codecs
    import re
    STAGE = 'sql-init'
    app = Flask('fixed_resumption_credential')
    app.secret_key = daconfig.get('secretkey', '38ihfiFehfoU34mcq_4clirglw3g4o87')
    app.config['SQLALCHEMY_DATABASE_URI'] = alchemy_connect_string
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'connect_args': alchemy_connect_args}
    db.init_app(app)
    namespace = dict(json=json, hashlib=hashlib, codecs=codecs, re=re, current_app=current_app,
                     r=r, serialized_api_key_writer=serialized_api_key_writer, random_alphanumeric=random_alphanumeric,
                     this_thread=this_thread, logmessage=logmessage)
    STAGE = 'api-compile'
    api = api_functions(checked(CODE / 'sources' / API, sources[API]), checked(CODE / 'sources' / CRYPTO, sources[CRYPTO]), namespace)
    STAGE = 'sql-init'
    with app.app_context():
        api.update(sql_engine=db.engine, sql_prefix=dbtableprefix,
                   sql_construction={'url': alchemy_connect_string, 'connect_args': alchemy_connect_args})
        result = operate(payload, h, api)
    # Nonsecret direct executed-import inventory bound by retained image material.
    STAGE = 'origins-publication'
    directory = h._open_directory(BASE / payload['credential']['binding']['run_id'])
    try:
        name = 'credential-' + payload['action'] + '-origins.json'
        raw = canonical(runtime_origins)
        try:
            fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        except FileExistsError:
            # Only authenticated fixed cleanup can replay completed evidence.
            # operate already checked the namespace/tombstone or actual absence.
            assert payload['action'] == 'revoke' and result['revoked'] and result['unlinked'], 'credential origins already published'
            assert h.checked_read(directory, name) == raw, 'credential cleanup origins changed'
        else:
            with os.fdopen(fd, 'wb') as output:
                output.write(raw); output.flush(); os.fsync(output.fileno())
        os.fsync(directory)
        assert h.checked_read(directory, name) == raw
    finally:
        os.close(directory)
    return result


def entrypoint():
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
                    os.write(output, DIAGNOSTICS.canonical(DIAGNOSTICS.envelope(ACTION, STAGE, DIAGNOSTICS.category(error))))
            except Exception:
                pass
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
