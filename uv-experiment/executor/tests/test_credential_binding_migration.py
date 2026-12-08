"""Frozen original candidate schema and a single additive migration head."""
import importlib.util
from pathlib import Path
import sys
from types import SimpleNamespace

from alembic.config import Config
from alembic.script import ScriptDirectory

ROOT = Path(__file__).resolve().parents[3]
VERSIONS = ROOT / 'docassemble_webapp/docassemble/webapp/alembic/versions'


def test_original_migration_column_set_stays_frozen_and_head_is_single(monkeypatch):
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.database', SimpleNamespace(dbtableprefix='test_', dbprefix='postgresql', daconfig={}))
    spec = importlib.util.spec_from_file_location('frozen_preparation_migration', VERSIONS / '05a100000001_managed_preparation.py')
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    created = []
    monkeypatch.setattr(migration, 'op', SimpleNamespace(execute=lambda ddl: created.append(ddl),
                                                       get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name='sqlite'))))
    migration.upgrade()
    assert not any(getattr(getattr(ddl, 'element', None), 'name', None) == 'test_managed_change_request' for ddl in created)
    assert 'managed_request_immutable' not in '\n'.join(map(str, created))
    candidate = next(ddl.element for ddl in created if ddl.element.name == 'test_managed_candidate')
    assert list(candidate.c.keys()) == ['id', 'requester_id', 'operation', 'request_digest', 'parent_id',
        'publication_generation', 'input_generation', 'target_generation', 'runtime_generation',
        'inputs', 'state', 'fence', 'claim_until', 'result', 'result_digest', 'ready_at', 'expires_at']
    config = Config()
    config.set_main_option('script_location', str(VERSIONS.parent))
    assert ScriptDirectory.from_config(config).get_heads() == ['027000000001']


def test_fixture_migration_follows_the_production_head_without_branching():
    """The proof-only fixture migration must extend the production head.

    It ships in the qualified image alongside the production versions, so
    branching from the same parent would create two heads and fresh database
    initialization would refuse - the failure mode that broke the container
    qualification at first boot (the web service never became ready).
    """
    import ast

    def revision_of(path):
        values = {}
        for node in ast.parse(path.read_text()).body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1 and
                    isinstance(node.targets[0], ast.Name) and node.targets[0].id in ('revision', 'down_revision')):
                values[node.targets[0].id] = ast.literal_eval(node.value)
        return values['revision'], values['down_revision']

    fixture = ROOT / 'uv-experiment/fixture/fixture_advanced_revision.py'
    graph = [revision_of(path) for path in [*VERSIONS.glob('*.py'), fixture]]
    revisions = {revision for revision, _ in graph}
    parents = {parent for _, parent in graph if parent}
    # Exactly one head across production plus the shipped fixture migration, and
    # the fixture migration is what terminates the chain.
    assert sorted(revisions - parents) == ['fixture_advanced_revision']
    assert fixture.read_text().count("down_revision = '027000000001'") == 1


def test_every_later_table_is_explicitly_excluded_from_original_migration(monkeypatch):
    """Live metadata additions cannot silently rewrite 05a1's original schema."""
    from docassemble.base.managed_records import preparation_tables
    import ast
    source = VERSIONS / '05a100000001_managed_preparation.py'
    tree = ast.parse(source.read_text())
    original = {'revision', 'installation_attempt', 'environment_state', 'package_identity',
                'requirement_contribution', 'host_environment', 'observed_config', 'candidate',
                'request_deduplication', 'preparation_worker', 'candidate_material'}
    later = set(preparation_tables()) - original
    for name in ('upgrade', 'downgrade'):
        function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)
        exclusions = [node for node in ast.walk(function) if isinstance(node, ast.Compare) and
                      any(isinstance(op, ast.NotIn) for op in node.ops)]
        excluded = {ast.literal_eval(item.slice) for node in exclusions
                    for item in node.comparators[0].elts if isinstance(item, ast.Subscript)}
        assert excluded == later
    explicit_creations = set()
    for path in VERSIONS.glob('*.py'):
        if path == source:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == 'CreateTable':
                for arg in node.args:
                    if isinstance(arg, ast.Subscript) and isinstance(arg.slice, ast.Constant):
                        explicit_creations.add(arg.slice.value)
    assert later <= explicit_creations


def test_request_migration_refuses_archival_downgrade(monkeypatch):
    import pytest
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.database', SimpleNamespace(dbtableprefix='test_'))
    spec = importlib.util.spec_from_file_location('request_migration', VERSIONS / '027000000001_managed_change_requests.py')
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with pytest.raises(RuntimeError, match='request history downgrade requires explicit archival migration'):
        migration.downgrade()
