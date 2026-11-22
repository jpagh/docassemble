"""No-connect defaultcreator identity: native 2.0.43 and image 2.0.51 source.

The image connect body below is verbatim create.py:647-667, SHA256
49d840a1060f46f7c994e202f2c43b4b715b34e3bd35afe1006b334acc28b972.
Only this closure is reconstructed; native dialect/pool/immutabledict are real.
This is not an actual-image or SQL-service integration test.
"""
import os
from collections import UserDict
from types import FunctionType

import pytest
from sqlalchemy import create_engine, event, util
from sqlalchemy.engine import make_url

from test_playground_control_authority import authority as authority
from test_playground_control_runner import credential_api as credential_api, credentials


SQLALCHEMY_2051_CONNECT = '''def connect(
    connection_record: Optional[ConnectionPoolEntry] = None,
) -> DBAPIConnection:
    if dialect._has_events:
        mutable_cargs = list(cargs_tup)
        mutable_cparams = dict(cparams)
        for fn in dialect.dispatch.do_connect:
            connection = cast(
                DBAPIConnection,
                fn(
                    dialect,
                    connection_record,
                    mutable_cargs,
                    mutable_cparams,
                ),
            )
            if connection is not None:
                return connection
        return dialect.connect(*mutable_cargs, **mutable_cparams)
    else:
        return dialect.connect(*cargs_tup, **cparams)
'''


def cells(creator):
    return dict(zip(creator.__code__.co_freevars,
                    (cell.cell_contents for cell in creator.__closure__ or ())))


def image_defaultcreator(engine, construction):
    """Stock 2.0.51 assembly, not a variable-renamed 2.0.43 connect function."""
    import importlib
    native = importlib.import_module('sqlalchemy.engine.create')
    namespace = dict(vars(native))
    source = 'def create_engine(cargs_tup, cparams, dialect):\n'
    source += ''.join('    ' + line + '\n' for line in SQLALCHEMY_2051_CONNECT.splitlines())
    source += '    return connect\n'
    exec(compile(source, 'sqlalchemy-2.0.51-defaultcreator', 'exec'), namespace)
    cargs_tup, _cparams = engine.dialect.create_connect_args(make_url(construction['url']))
    cparams = util.immutabledict(_cparams).union(construction['connect_args'])
    creator = namespace['create_engine'](cargs_tup, cparams, engine.dialect)
    assert creator.__module__ == 'sqlalchemy.engine.create'
    assert creator.__qualname__ == 'create_engine.<locals>.connect'
    assert set(cells(creator)) == {'cargs_tup', 'cparams', 'dialect'}
    return creator


def replace_cells(creator, **changes):
    bindings = cells(creator)
    bindings.update(changes)
    def cell(value):
        return (lambda: value).__closure__[0]
    changed = FunctionType(creator.__code__, creator.__globals__, creator.__name__,
                           creator.__defaults__, tuple(cell(bindings[name]) for name in creator.__code__.co_freevars))
    changed.__qualname__ = creator.__qualname__
    return changed


@pytest.fixture
def no_connect(monkeypatch):
    attempts = []
    def refuse(*args, **kwargs):
        attempts.append('connect')
        pytest.fail('SQL identity attempted a connection')
    import sqlite3.dbapi2
    import psycopg2
    import socket
    monkeypatch.setattr(sqlite3, 'connect', refuse)
    monkeypatch.setattr(sqlite3.dbapi2, 'connect', refuse)
    monkeypatch.setattr(psycopg2, 'connect', refuse)
    monkeypatch.setattr(socket, 'socket', refuse)
    monkeypatch.setattr(socket, 'getaddrinfo', refuse)
    engine = create_engine('sqlite://')
    try:
        assert engine.dialect.loaded_dbapi.connect is refuse
    finally:
        engine.dispose()
    for name in tuple(os.environ):
        if name.startswith('PG'):
            monkeypatch.delenv(name)
    yield attempts
    assert attempts == []


CASES = [
    ('sqlite://', {}),
    ('postgresql+psycopg2://synthetic:synthetic-password@sql.invalid:5432/synthetic', {}),
    ('postgresql+psycopg2://synthetic:synthetic-password@sql.invalid:5432/synthetic', {'sslmode': 'require'}),
    ('postgresql+psycopg2://synthetic:synthetic-password@sql.invalid:5432/synthetic', {'dbname': 'effective-override'}),
]


@pytest.mark.parametrize('url,connect_args', CASES)
def test_sqlalchemy_2043_and_2051_defaultcreator_same_effective_identity(no_connect, url, connect_args):
    helper = credentials()
    construction = {'url': url, 'connect_args': connect_args}
    old, new = (create_engine(url, connect_args=connect_args) for _ in range(2))
    try:
        assert set(cells(old.pool._creator)) == {'cargs', 'cparams', 'dialect'}
        assert type(cells(old.pool._creator)['cargs']) is list
        assert type(cells(old.pool._creator)['cparams']) is dict
        new.pool._creator = image_defaultcreator(new, construction)
        assert type(cells(new.pool._creator)['cargs_tup']) in (list, tuple)
        assert type(cells(new.pool._creator)['cparams']) is util.immutabledict
        before = helper.sql_identity(old, 'proof_', construction)
        after = helper.sql_identity(new, 'proof_', construction)
        assert helper.canonical(before) == helper.canonical(after)
        assert helper.fingerprint('sql', before) == helper.fingerprint('sql', after)
        assert type(after['dbapi_args']) is list and type(after['dbapi_kwargs']) is dict
        for _ in range(2):
            assert helper.canonical(helper.sql_identity(new, 'proof_', construction)) == helper.canonical(before)
    finally:
        old.dispose(); new.dispose()


@pytest.mark.parametrize('args_type', [list, tuple])
def test_sqlalchemy_2051_exact_positional_containers_normalize_to_2043_list(no_connect, args_type):
    helper = credentials(); construction = {'url': 'sqlite://', 'connect_args': {}}
    engine = create_engine(construction['url'])
    original = helper.canonical(helper.sql_identity(engine, 'proof_', construction))
    creator = image_defaultcreator(engine, construction)
    engine.pool._creator = replace_cells(creator, cargs_tup=args_type(cells(creator)['cargs_tup']))
    assert helper.canonical(helper.sql_identity(engine, 'proof_', construction)) == original
    engine.dispose()


class ForeignDict(dict):
    def items(self):
        pytest.fail('foreign dict executed')


class ForeignImmutable(util.immutabledict):
    def items(self):
        pytest.fail('foreign immutable subclass executed')


class ForeignList(list):
    def __iter__(self):
        pytest.fail('foreign list executed')


class ForeignTuple(tuple):
    def __iter__(self):
        pytest.fail('foreign tuple executed')


class ForeignMapping(UserDict):
    def __iter__(self):
        pytest.fail('foreign mapping executed')
    def items(self):
        pytest.fail('foreign mapping executed')


@pytest.mark.parametrize('shape', ['2043', '2051'])
@pytest.mark.parametrize('changed', ['mixed-params', 'dict-subclass', 'immutable-subclass', 'mapping', 'type-spoof', 'args-list-subclass', 'args-tuple-subclass', 'args-object', 'dialect'])
def test_sqlalchemy_defaultcreator_refuses_mixed_cells_foreign_types_without_coercion(no_connect, shape, changed):
    helper = credentials(); construction = {'url': 'sqlite://', 'connect_args': {}}
    engine = create_engine(construction['url'])
    creator = engine.pool._creator if shape == '2043' else image_defaultcreator(engine, construction)
    args_name = 'cargs' if shape == '2043' else 'cargs_tup'
    bindings = cells(creator)
    if changed == 'mixed-params':
        changes = {'cparams': util.immutabledict(bindings['cparams']) if shape == '2043' else dict(bindings['cparams'])}
    elif changed == 'dict-subclass': changes = {'cparams': ForeignDict(bindings['cparams'])}
    elif changed == 'immutable-subclass': changes = {'cparams': ForeignImmutable(bindings['cparams'])}
    elif changed == 'mapping': changes = {'cparams': ForeignMapping(dict(bindings['cparams']))}
    elif changed == 'type-spoof':
        spoof = type('immutabledict', (ForeignDict,), {'__module__': type(util.immutabledict()).__module__})
        changes = {'cparams': spoof(bindings['cparams'])}
    elif changed == 'args-list-subclass': changes = {args_name: ForeignList(bindings[args_name])}
    elif changed == 'args-tuple-subclass': changes = {args_name: ForeignTuple(bindings[args_name])}
    elif changed == 'args-object': changes = {args_name: lambda: pytest.fail('foreign args executed')}
    else: changes = {'dialect': object()}
    engine.pool._creator = replace_cells(creator, **changes)
    with pytest.raises(AssertionError, match='unsupported SQL creator'):
        helper.sql_identity(engine, 'proof_', construction)
    engine.dispose()


@pytest.mark.parametrize('shape', ['2043', '2051'])
@pytest.mark.parametrize('changed', ['module', 'qualname', 'unknown-cells', 'extra-cells', 'mixed-cells', 'custom-creator', 'do-connect', 'engine-connect', 'pool-connect'])
def test_sqlalchemy_defaultcreator_tampering_and_custom_hooks_stay_refused(no_connect, monkeypatch, shape, changed):
    import sqlalchemy
    # A known-looking version never establishes trust in a creator or its cells.
    monkeypatch.setattr(sqlalchemy, '__version__', '2.0.51')
    helper = credentials(); construction = {'url': 'sqlite://', 'connect_args': {}}
    engine = create_engine(construction['url'])
    creator = engine.pool._creator if shape == '2043' else image_defaultcreator(engine, construction)
    engine.pool._creator = creator
    callback = lambda *args: pytest.fail('custom callback executed')
    if changed == 'module': creator.__module__ = 'foreign.sqlalchemy.engine.create'
    elif changed == 'qualname': creator.__qualname__ = 'create_engine.<locals>.foreign'
    elif changed in ('unknown-cells', 'extra-cells', 'mixed-cells'):
        namespace = {'__name__': 'sqlalchemy.engine.create'}
        captures = {'extra-cells': 'cargs_tup, cparams, dialect, extra',
                    'mixed-cells': 'cargs, cargs_tup, cparams, dialect',
                    'unknown-cells': 'args, params, dialect'}[changed]
        exec('def create_engine(' + captures + '):\n    def connect():\n        return (' + captures + ')\n    return connect\n', namespace)
        engine.pool._creator = namespace['create_engine'](*([None] * len(captures.split(','))))
    elif changed == 'custom-creator': engine.pool._creator = callback
    elif changed == 'do-connect': event.listen(engine.dialect, 'do_connect', callback)
    elif changed == 'engine-connect': event.listen(engine, 'engine_connect', callback)
    else: event.listen(engine.pool, 'connect', callback)
    with pytest.raises(AssertionError, match='unsupported SQL'):
        helper.sql_identity(engine, 'proof_', construction)
    engine.dispose()


@pytest.mark.parametrize('value', [ForeignDict(), ForeignMapping(), ForeignImmutable(), util.immutabledict(), lambda: None, {1: 'foreign'}, {'callback': lambda: None}])
def test_identity_value_still_refuses_all_nonbuiltin_mappings_and_callbacks(value):
    with pytest.raises(AssertionError): credentials().identity_value(value)


@pytest.mark.parametrize('changed', ['args', 'params', 'password', 'host', 'port', 'database', 'prefix', 'options', 'libpq', 'uid', 'tls-file'])
def test_sqlalchemy_2051_effective_targets_args_secret_and_context_are_fingerprinted(no_connect, monkeypatch, tmp_path, changed):
    helper = credentials()
    url, options = CASES[1]
    construction = {'url': url, 'connect_args': dict(options)}
    if changed == 'tls-file':
        certificate = tmp_path / 'synthetic-root.pem'; certificate.write_bytes(b'synthetic-one')
        construction['connect_args']['sslrootcert'] = str(certificate)
    engine = create_engine(url, connect_args=construction['connect_args'])
    engine.pool._creator = image_defaultcreator(engine, construction)
    before = helper.fingerprint('sql', helper.sql_identity(engine, 'proof_', construction))
    prefix = 'proof_'
    if changed in ('args', 'params'):
        creator = engine.pool._creator
        changes = {'cargs_tup': ['synthetic-positional']} if changed == 'args' else {'cparams': cells(creator)['cparams'].union({'dbname': 'effective-changed'})}
        engine.pool._creator = replace_cells(creator, **changes)
    elif changed in ('password', 'host', 'port', 'database'):
        updated = make_url(url).set(**{changed: 5433 if changed == 'port' else 'synthetic-changed'})
        construction = {'url': updated.render_as_string(hide_password=False), 'connect_args': {}}
        engine.dispose(); engine = create_engine(updated)
        engine.pool._creator = image_defaultcreator(engine, construction)
    elif changed == 'prefix': prefix = 'changed_'
    elif changed == 'options': construction['connect_args']['sslmode'] = 'require'; engine.pool._creator = image_defaultcreator(engine, construction)
    elif changed == 'libpq': monkeypatch.setenv('PGAPPNAME', 'synthetic-changed')
    elif changed == 'uid': monkeypatch.setattr(helper.os, 'geteuid', lambda: 12345)
    else: certificate.write_bytes(b'synthetic-two')
    after = helper.fingerprint('sql', helper.sql_identity(engine, prefix, construction))
    assert before != after
    engine.dispose()


@pytest.mark.parametrize('changed', ['target', 'service-env', 'service-params', 'param-key', 'param-callback'])
def test_sqlalchemy_2051_target_indirection_and_invalid_parameters_stay_refused(no_connect, monkeypatch, changed):
    helper = credentials(); url, options = CASES[1]
    construction = {'url': url, 'connect_args': dict(options)}
    engine = create_engine(url); creator = image_defaultcreator(engine, construction)
    engine.pool._creator = creator
    if changed == 'target': construction['url'] = 'sqlite://'
    elif changed == 'service-env': monkeypatch.setenv('PGSERVICE', 'synthetic-service')
    else:
        key, value = {'service-params': ('service', 'synthetic-service'), 'param-key': (1, 'synthetic'), 'param-callback': ('callback', lambda: pytest.fail('parameter callback executed'))}[changed]
        engine.pool._creator = replace_cells(creator, cparams=cells(creator)['cparams'].union({key: value}))
    with pytest.raises(AssertionError): helper.sql_identity(engine, 'proof_', construction)
    engine.dispose()


@pytest.mark.parametrize('changed', [None, 'secret', 'redis-db', 'sql-args', 'sql-params', 'sql-prefix'])
def test_sqlalchemy_2051_provision_revoke_same_context_bytes_and_changed_namespace_refusal(credential_api, monkeypatch, changed):
    w = credential_api
    # Identity engine never connects. The existing source writer separately uses
    # its fixture SQLite engine for serialization; no external SQL/Redis service.
    construction = dict(w.api['sql_construction'])
    engine = create_engine(construction['url'], connect_args=construction['connect_args'])
    monkeypatch.setattr(engine.dialect, 'connect', lambda *args, **kwargs: pytest.fail('identity engine connected'))
    w.api['sql_engine'] = engine
    engine.pool._creator = image_defaultcreator(engine, construction)
    before = w.module.canonical(w.module.authentication_context(w.payload['credential'], w.api))
    assert w.module.operate(w.payload, w.h, w.api) == {'provisioned': True}
    assert w.module.canonical(w.module.authentication_context(w.payload['credential'], w.api)) == before
    saved = (w.directory / 'terminal-credential-context.json').read_bytes()
    escrow = (w.directory / 'terminal-credential.json').read_bytes()
    records = dict(w.records)
    creator = engine.pool._creator
    if changed == 'secret': monkeypatch.setattr(w.api['current_app']._get_current_object(), 'secret_key', 'synthetic-changed-secret')
    elif changed == 'redis-db': w.api['r'].connection_pool.connection_kwargs['db'] = 9
    elif changed == 'sql-args': engine.pool._creator = replace_cells(creator, cargs_tup=['synthetic-changed'])
    elif changed == 'sql-params': engine.pool._creator = replace_cells(creator, cparams=cells(creator)['cparams'].union({'check_same_thread': False}))
    elif changed == 'sql-prefix': w.api['sql_prefix'] = 'changed_'
    w.payload['action'] = 'revoke'
    if changed is not None:
        monkeypatch.setattr(w.api['r'], 'get', lambda *args: pytest.fail('changed context reached store lookup'))
        with pytest.raises(AssertionError, match='authority context changed'):
            w.module.operate(w.payload, w.h, w.api)
        assert w.records == records and all(action != 'delete' for action, _ in w.mutations)
        assert (w.directory / 'terminal-credential-context.json').read_bytes() == saved
        assert (w.directory / 'terminal-credential.json').read_bytes() == escrow
    else:
        assert w.module.operate(w.payload, w.h, w.api) == {'revoked': True, 'unlinked': True, 'credential_created': True}
        assert w.module.canonical(w.module.authentication_context(w.payload['credential'], w.api)) == before
        assert not w.records and not (w.directory / 'terminal-credential.json').exists()
    engine.dispose()
