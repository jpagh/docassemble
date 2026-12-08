"""Unchanged ML replay preserves source mtimes and real Playground ZIP bytes."""
import importlib.util
import json
import os
from pathlib import Path
import re
import pytest
from types import SimpleNamespace

from sqlalchemy import column

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('ml_playground_fixture', ROOT / 'uv-experiment/preparation/playground_fixture.py')
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


@pytest.mark.parametrize('existing_format', ['canonical', 'compact'])
def test_unchanged_ml_hook_preserves_zip_bytes_and_changed_content_updates(tmp_path, existing_format):
    generated = fixture.generator(tmp_path / 'generator')
    directory = generated['SavedFile'](2, True, 'playgroundsources')
    source = directory / 'ml-example.json'
    payload = {'training': [{'independent': None, 'dependent': None}]}
    source.write_text(json.dumps(payload, sort_keys=True, indent=2 if existing_format == 'canonical' else None))
    os.utime(source, (1700000000, 1700000000))
    records = [SimpleNamespace(group_id='docassemble.playground2:data/sources/ml-example.json:training',
                               independent=None, dependent=None, key=None)]
    session = SimpleNamespace(execute=lambda stmt: SimpleNamespace(all=lambda: records))
    finalized = []
    class Playground:
        def __init__(self, *args, **kwargs):
            self.directory = str(directory)
        def list_of_files(self):
            return [source.name]
        def fix(self):
            pass
        def write_as_json(self, obj, **kwargs):
            source.write_text(json.dumps(obj, sort_keys=True, indent=2))
        def finalize(self):
            finalized.append(True)
    namespace = {'re': re, 'os': os, 'json': json, 'db': SimpleNamespace(session=session),
                 'select': __import__('sqlalchemy').select,
                 'MachineLearning': SimpleNamespace(**{key: column(key) for key in (
                     'id', 'group_id', 'independent', 'dependent', 'key')}),
                 'is_package_ml': lambda parts: True, 'project_name': lambda project: '',
                 'directory_for': lambda area, project: area.directory, 'SavedFile': Playground,
                 'logmessage': lambda message: (_ for _ in ()).throw(AssertionError(message))}
    fixture.functions('docassemble_webapp/docassemble/webapp/ml/hooks.py',
                      {'write_ml_source', 'fix_ml_files'}, namespace)
    info = fixture.package_info(sources_files=[source.name])
    def archive():
        with generated['make_package_zip']('Example', info, fixture.author_info(), 'UTC', strict=True) as handle:
            handle.seek(0)
            return handle.read()
    before = archive()
    stamp = source.stat().st_mtime_ns
    namespace['fix_ml_files'](2, 'default')
    namespace['fix_ml_files'](2, 'default')
    assert source.stat().st_mtime_ns == stamp
    assert archive() == before
    assert finalized == []
    records[0].key = 'changed'
    namespace['fix_ml_files'](2, 'default')
    assert source.stat().st_mtime_ns != stamp
    assert json.loads(source.read_text())['training'][0]['key'] == 'changed'
    assert archive() != before
    assert finalized == [True]


def test_overlay_ml_replay_updates_only_staging_copy_and_preserves_installed_training(tmp_path):
    import codecs
    import pickle
    import shutil
    import zipfile
    generated = fixture.generator(tmp_path / 'scratch')
    source = tmp_path / 'original-ml.json'
    source.write_text('{"training": [{"independent": "old", "dependent": "old"}]}')
    original = source.read_bytes(), source.stat().st_mtime_ns
    directory = generated['SavedFile'](2, True, 'playgroundsources')
    target = directory / 'ml-example.json'
    shutil.copy2(source, target)
    records = [SimpleNamespace(group_id='docassemble.playground2:data/sources/ml-example.json:training',
                               independent=codecs.encode(pickle.dumps('current input'), 'base64').decode(),
                               dependent=codecs.encode(pickle.dumps('current answer'), 'base64').decode(), key='new')]
    def forbidden(*args, **kwargs):
        raise AssertionError('source storage repair or finalize called')
    scratch = SimpleNamespace(fix=lambda: None, finalize=forbidden,
        write_as_json=lambda output, **kwargs: target.write_text(json.dumps(output, sort_keys=True, indent=2)))
    namespace = {'re': re, 'os': os, 'json': json, 'codecs': codecs,
                 'fix_pickle_obj': pickle.loads,
                 'db': SimpleNamespace(session=SimpleNamespace(execute=lambda stmt: SimpleNamespace(all=lambda: records))),
                 'select': __import__('sqlalchemy').select,
                 'MachineLearning': SimpleNamespace(**{key: column(key) for key in ('id', 'group_id', 'independent', 'dependent', 'key')}),
                 'is_package_ml': lambda parts: True, 'project_name': lambda project: '', 'directory_for': forbidden}
    fixture.functions('docassemble_webapp/docassemble/webapp/ml/hooks.py', {'write_ml_source'}, namespace)
    assert namespace['write_ml_source'](scratch, 2, 'default', target.name, False, source_directory=str(directory))
    expected = {'training': [{'independent': 'current input', 'dependent': 'current answer', 'key': 'new'}]}
    assert json.loads(target.read_text()) == expected
    assert (source.read_bytes(), source.stat().st_mtime_ns) == original
    with generated['make_package_zip']('Example', fixture.package_info(sources_files=[target.name]), fixture.author_info(), 'UTC', strict=True) as archive:
        with zipfile.ZipFile(archive) as package:
            assert json.loads(package.read('docassemble-Example/docassemble/Example/data/sources/ml-example.json')) == expected


@pytest.fixture
def evaluated_ml_writer(tmp_path):
    import codecs
    import pickle
    from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, select
    engine = create_engine('sqlite://')
    table = Table('training', MetaData(), Column('id', Integer, primary_key=True),
                  *(Column(name, String) for name in ('group_id', 'independent', 'dependent', 'key')))
    table.metadata.create_all(engine)
    connection = engine.connect()
    namespace = {'re': re, 'os': os, 'json': json, 'codecs': codecs, 'fix_pickle_obj': pickle.loads,
                 'db': SimpleNamespace(session=connection), 'select': select,
                 'MachineLearning': SimpleNamespace(**{name: table.c[name] for name in table.c.keys()}),
                 'is_package_ml': lambda parts: len(parts) == 3,
                 'project_name': lambda project: '' if project == 'default' else project,
                 'directory_for': lambda *args: str(tmp_path)}
    fixture.functions('docassemble_webapp/docassemble/webapp/ml/hooks.py', {'write_ml_source'}, namespace)
    def insert(group_id, independent='private', dependent='private', key='secret'):
        connection.execute(table.insert().values(group_id=group_id,
            independent=codecs.encode(pickle.dumps(independent), 'base64').decode(),
            dependent=codecs.encode(pickle.dumps(dependent), 'base64').decode(), key=key))
    yield namespace['write_ml_source'], insert
    connection.close()
    engine.dispose()


@pytest.mark.parametrize('project', ['3', '_', 'Alpha'])
def test_ml_query_rejects_ambiguous_project_and_excludes_other_owner(evaluated_ml_writer, tmp_path, project):
    write, insert = evaluated_ml_writer
    insert('docassemble.playground23:data/sources/ml-example.json:training')
    target = tmp_path / 'ml-example.json'
    scratch = SimpleNamespace(fix=lambda: None, write_as_json=lambda data, **kw: target.write_text(json.dumps(data)), finalize=lambda: None)
    if project in ('3', '_'):
        with pytest.raises(ValueError, match='namespace'):
            write(scratch, 2, project, target.name, False, source_directory=str(tmp_path))
    else:
        write(scratch, 2, project, target.name, False, source_directory=str(tmp_path))
        assert json.loads(target.read_text()) == {}


@pytest.mark.parametrize('symbol', ['%', '_', '*'])
def test_ml_query_matches_literal_filename_wildcards(evaluated_ml_writer, tmp_path, symbol):
    write, insert = evaluated_ml_writer
    filename = 'ml-' + symbol + '-example.json'
    insert('docassemble.playground2:data/sources/ml-X-example.json:training', 'wrong')
    insert('docassemble.playground2:data/sources/' + filename + ':training', 'literal')
    target = tmp_path / filename
    scratch = SimpleNamespace(fix=lambda: None, write_as_json=lambda data, **kw: target.write_text(json.dumps(data)), finalize=lambda: None)
    write(scratch, 2, 'default', filename, False, source_directory=str(tmp_path))
    assert json.loads(target.read_text())['training'][0]['independent'] == 'literal'


@pytest.mark.parametrize('state', ['seed-stale', 'seed-absent', 'missing-stale', 'missing-absent', 'database', 'database-invalid-seed', 'invalid-stale', 'invalid-absent'])
def test_overlay_ml_empty_database_authority_is_explicit_and_never_merges(evaluated_ml_writer, tmp_path, state):
    write, insert = evaluated_ml_writer
    target = tmp_path / 'ml-example.json'
    stale = {'stale': [{'independent': 'stale'}]}
    original = tmp_path / 'original.json'
    seed = {'training': [{'independent': 'source', 'dependent': 'seed', 'key': 'seed-key'}]}
    original.write_text(json.dumps(seed))
    before = original.read_bytes(), original.stat().st_mtime_ns
    if state.endswith('stale') or state.startswith('database'):
        target.write_text(json.dumps(stale))
    authority = []
    writes = []
    def serialize(data, **kw):
        writes.append(data)
        target.write_text(json.dumps(data, sort_keys=True, indent=2))
    scratch = SimpleNamespace(fix=lambda: None, write_as_json=serialize, finalize=lambda: pytest.fail('source finalization'))
    if state.startswith('database'):
        insert('docassemble.playground2:data/sources/ml-example.json:training', 'database', 'answer', 'db-key')
    training_source = seed if state.startswith('seed') or state == 'database' else [] if state.startswith('invalid') or state == 'database-invalid-seed' else None
    if state == 'missing-stale' or state.startswith('invalid'):
        with pytest.raises(ValueError):
            write(scratch, 2, 'default', target.name, False, source_directory=str(tmp_path), training_source=training_source)
    else:
        write(scratch, 2, 'default', target.name, False, source_directory=str(tmp_path), training_source=training_source, authority_used=authority)
        expected = {'training': [{'independent': 'database', 'dependent': 'answer', 'key': 'db-key'}]} if state.startswith('database') else seed if state.startswith('seed') else {}
        assert target.read_bytes() == json.dumps(expected, sort_keys=True, indent=2).encode()
        assert writes == [expected] and 'stale' not in target.read_text()
        assert authority == ['database' if state.startswith('database') else 'source' if state.startswith('seed') else 'empty']
    assert (original.read_bytes(), original.stat().st_mtime_ns) == before


def test_overlay_ml_database_authority_forces_fresh_serialized_bytes(evaluated_ml_writer, tmp_path):
    write, insert = evaluated_ml_writer
    insert('docassemble.playground2:data/sources/ml-example.json:training', 'database', 'answer', 'key')
    output = {'training': [{'independent': 'database', 'dependent': 'answer', 'key': 'key'}]}
    path = tmp_path / 'ml-example.json'
    path.write_text(json.dumps(output, separators=(',', ':')))
    scratch = SimpleNamespace(fix=lambda: None, write_as_json=lambda data, **kw: path.write_text(json.dumps(data, sort_keys=True, indent=2)))
    write(scratch, 2, 'default', path.name, False, source_directory=str(tmp_path))
    assert path.read_bytes() == json.dumps(output, sort_keys=True, indent=2).encode()
