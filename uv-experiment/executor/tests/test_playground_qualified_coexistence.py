"""Qualified overlay coexistence keeps the exact managed transaction isolated."""
import ast
from copy import deepcopy
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from playground_overlay_fixture import ROOT

PROOF = ROOT / 'uv-experiment/preparation/playground_install_proof.py'
DIST = 'docassemble-qualified26'


def functions(*names, **namespace):
    tree = ast.parse(PROOF.read_text())
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in names]
    assert {node.name for node in nodes} == set(names)
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(PROOF), 'exec'), namespace)
    return SimpleNamespace(**namespace)


@pytest.mark.parametrize('mutation', ['none', 'slot', 'extra-overlay', 'owner', 'invalid-slot', 'inventory', 'material',
                                      'manifest', 'image-bundle', 'published-inventory', 'published-metadata',
                                      'retained-material', 'retained-path', 'missing-bundle'])
def test_qualified_overlay_isolation_rejects_catalog_drift_and_every_managed_root(tmp_path, mutation):
    import re
    site, image, retained = tmp_path / 'site', tmp_path / 'image-bundles', tmp_path / 'retained'
    site.mkdir()
    (image / 'runtime-r1').mkdir(parents=True)
    digest = 'd' * 64
    bundle = retained / digest
    bundle.mkdir(parents=True)
    (bundle / 'installed-material.json').write_text('{}')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text('{}')
    expected = {DIST: {'owner': '1', 'import_name': 'docassemble.Qualified26', 'slot': 'a' * 32}}
    observed = deepcopy(expected)
    inventory, material = {'core': '1'}, {'core.py': 'sha256'}
    published = {'digest': digest, 'inventory': {'docassemble-scratch26': {'version': '1'}}}
    if mutation == 'slot':
        observed[DIST]['slot'] = 'b' * 32
    elif mutation == 'extra-overlay':
        observed['other'] = deepcopy(observed[DIST])
    elif mutation == 'owner':
        expected[DIST]['owner'] = '2'
    elif mutation == 'invalid-slot':
        expected[DIST]['slot'] = 'not-a-slot'
    elif mutation == 'inventory':
        inventory[DIST] = '1'
    elif mutation == 'material':
        material['docassemble/Qualified26/__init__.py'] = 'hash'
    elif mutation == 'manifest':
        manifest.write_text(json.dumps({'inventory': {DIST: '1'}}))
    elif mutation == 'image-bundle':
        (image / 'runtime-r1' / 'uv.lock').write_text('name = "docassemble-qualified26"')
    elif mutation == 'published-inventory':
        published['inventory'][DIST] = {'version': '1'}
    elif mutation == 'published-metadata':
        published['source'] = 'docassemble.Qualified26'
    elif mutation == 'retained-material':
        (bundle / 'installed-material.json').write_text('{"docassemble/Qualified26/test.yml":"hash"}')
    elif mutation == 'retained-path':
        (bundle / 'Qualified26.whl').touch()
    elif mutation == 'missing-bundle':
        (bundle / 'installed-material.json').unlink()
        bundle.rmdir()
    (site / 'active.json').write_text(json.dumps(observed))
    helper = functions('assert_bundle_excludes_qualified_overlay', 'assert_qualified_overlay_isolated',
                       QUALIFIED_OVERLAY=DIST, SITE=site, STORE=retained, json=json, re=re,
                       inspect_environment=lambda _: inventory, inspect_material=lambda _: material)
    paths = SimpleNamespace(runtime_venv=tmp_path / 'runtime', manifest_file=manifest, bundles_dir=image)
    if mutation == 'none':
        helper.assert_qualified_overlay_isolated(paths, expected, published)
    else:
        with pytest.raises(AssertionError):
            helper.assert_qualified_overlay_isolated(paths, expected, published)


@pytest.mark.parametrize('failure', ['none', 'static-status', 'static-bytes', 'interview', 'health'])
def test_qualified_overlay_surface_requires_actual_interview_static_and_health(failure):
    calls = []
    def request(path):
        calls.append(path)
        if path.startswith('/packagestatic'):
            return (404 if failure == 'static-status' else 200, 'wrong' if failure == 'static-bytes' else 'qualified scratch resource')
        return (404 if failure == 'interview' else 200), 'interview'
    def health(_):
        if failure == 'health':
            raise AssertionError('not ready')
    helper = functions('assert_qualified_overlay_surface', health=health)
    if failure == 'none':
        helper.assert_qualified_overlay_surface(request)
        assert len(calls) == 2
    else:
        with pytest.raises(AssertionError):
            helper.assert_qualified_overlay_surface(request)


def test_control_keeps_qualified_overlay_present_before_during_and_after_same_zip_transaction():
    tree = ast.parse(PROOF.read_text())
    control = next(node for node in ast.walk(tree) if isinstance(node, ast.If) and ast.unparse(node.test) == "stage == 'control'" and
                   any(isinstance(child, ast.Assign) and any(isinstance(target, ast.Name) and target.id == 'submitted'
                       for target in child.targets) for child in node.body))
    body = ast.unparse(control)
    assert body.index('programs ==') < body.index('install_qualified_overlay(') < body.index("request('/api/package',")
    assert body.index('install_qualified_overlay(') < body.index("applied['terminal_outcome'] == 'applied-normal'")
    checkpoint = next(node for node in ast.walk(tree) if isinstance(node, ast.If) and ast.unparse(node.test) == "stage == 'control-checkpoint'")
    block = ast.unparse(checkpoint)
    assert "assert_qualified_overlay_isolated(paths, overlay_catalog, expected['published_bundle'])" in block
    assert 'assert_qualified_overlay_surface(request)' in block
    assert block.index('assert_qualified_overlay_isolated(') < block.index('qualified_checkpoint(') < block.rindex('assert_qualified_overlay_isolated(')
    readback = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'control_readback')
    assert 'assert_control_authority(' in ast.unparse(readback)
    successor = next(node for node in ast.walk(tree) if isinstance(node, ast.If) and 'control-restart' in ast.unparse(node.test) and 'handoff.previous' in ast.unparse(node))
    resumed = ast.unparse(successor)
    assert "assert_qualified_overlay_isolated(paths, overlay_catalog, expected['published_bundle'])" in resumed
    assert 'assert_qualified_overlay_surface(request)' in resumed
    assert resumed.count('restart_reader.readback(') == 2 and "'control-result.json').read_text()" not in resumed
    restart_source = PROOF.with_name('playground_control_restart.py').read_text()
    assert 'restart=True' in restart_source and 'resumption._protected(current, self.original)' in restart_source
    assert "method='DELETE'" not in body and "method='DELETE'" not in resumed


@pytest.mark.parametrize('failure', ['none', 'refusal', 'managed-mutation'])
def test_qualified_overlay_install_executes_upload_and_snapshot_guard(tmp_path, monkeypatch, failure):
    import re
    import zipfile
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    from playground_fixture import generator, package_info, author_info
    site = tmp_path / 'site'
    site.mkdir()
    paths = SimpleNamespace(runtime_venv=tmp_path / 'runtime')
    baseline = {'inventory': {'core': '1'}, 'manifest': 'original', 'rows': [], 'bundle_hashes': {}}
    snapshots = iter([deepcopy(baseline), dict(deepcopy(baseline), manifest='changed') if failure == 'managed-mutation' else deepcopy(baseline)])
    catalog = {DIST: {'owner': '1', 'import_name': 'docassemble.Qualified26', 'slot': 'a' * 32}}
    uploads, saved = [], []
    def request(path, **kwargs):
        assert path == '/api/playground_overlay' and kwargs['key'] == 'admin-key'
        uploads.append(kwargs['upload'])
        with zipfile.ZipFile(kwargs['upload']) as archive:
            assert any('Qualified26/data/questions/test.yml' in name for name in archive.namelist())
            assert any('Qualified26/data/static/test.txt' in name for name in archive.namelist())
        (site / 'active.json').write_text(json.dumps(catalog))
        return (409 if failure == 'refusal' else 200), json.dumps({'kind': 'playground-overlay', 'status': 'installed'})
    def require_upload_response(stage, endpoint, response):
        assert response[0] == 200
    helper = functions('assert_no_overlay_state', 'install_qualified_overlay',
        os=SimpleNamespace(environ={'DA_PLAYGROUND_OVERLAY_ENABLED': 'true'}), ROOT=tmp_path, SITE=site,
        Path=Path, json=json, generator=generator, package_info=package_info, author_info=author_info,
        snapshot=lambda *args: next(snapshots), require_upload_response=require_upload_response,
        assert_qualified_overlay_isolated=lambda *args: None, assert_qualified_overlay_surface=lambda _: None,
        save=lambda *args: saved.append(args), re=re, hashlib=hashlib)
    if failure == 'none':
        assert helper.install_qualified_overlay(paths, None, '', None, request, 'admin-key') == catalog
        assert saved[0][1]['managed_unchanged'] is True and len(uploads) == 1
    else:
        with pytest.raises(AssertionError):
            helper.install_qualified_overlay(paths, None, '', None, request, 'admin-key')
        assert saved == []
