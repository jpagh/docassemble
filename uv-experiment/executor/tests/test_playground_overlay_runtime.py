"""Late scratch import discovery and local errors, including real resources."""
import json
import os
import subprocess
import sys
import zipfile

import pytest
from flask import Flask, g
from playground_overlay_fixture import WEB, wheel


def process(tmp_path, *, legacy=False, broken=False):
    scratch = tmp_path / 'scratch'
    scratch.mkdir(mode=0o700)
    site = scratch / 'packages' / ('a' * 32) / 'site'
    with zipfile.ZipFile(wheel(tmp_path, broken=broken)) as archive:
        archive.extractall(site)
    (scratch / 'active.json').write_text(json.dumps({'docassemble-example': {'owner': '2', 'project': 'default', 'name': 'docassemble-example', 'import_name': 'docassemble.Example', 'slot': 'a' * 32}}))
    locked = tmp_path / 'locked' / 'lib' / 'python3.14' / 'site-packages'
    (locked / 'docassemble' / 'base').mkdir(parents=True)
    (locked / 'docassemble' / 'base' / '__init__.py').write_text('origin="locked"')
    if legacy:
        (locked / 'docassemble' / '__init__.py').write_text('__path__ = [__path__[0]]')
    (site / 'sentinel.pth').write_text('import os; os._exit(99)')
    # Invalid hooks are skipped; remove it for subsequent positive discovery.
    code = f'''
import importlib, importlib.util, json, os, sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from flask import Flask, g
sys.path.insert(0, {str(locked)!r})
package = ModuleType('docassemble.webapp.packages')
package.__path__ = [{str(WEB / 'packages')!r}]
sys.modules['docassemble.webapp.packages'] = package
core = importlib.import_module('docassemble.webapp.packages.playground_overlay')
runtime = importlib.import_module('docassemble.webapp.packages.playground_overlay_runtime')
core.configured_root = lambda **kw: Path({str(scratch)!r})
core.runtime_sites = lambda: [Path({str(locked)!r})]
import docassemble.base
assert docassemble.base.origin == 'locked'
assert 'docassemble.Example' not in sys.modules
assert runtime.refresh() == {{}}
Path({str(site / 'sentinel.pth')!r}).unlink()
entries = runtime.refresh()
assert entries and 'docassemble.Example' not in sys.modules
sys.meta_path.insert(0, runtime.ScratchImportGuard())
try:
 import docassemble.Example
except ImportError:
 pass
else:
 raise AssertionError('context-free scratch import allowed')
assert sys.path.index({str(locked)!r}) < sys.path.index({str(site)!r})
app = Flask(__name__)
with app.test_request_context('/interview?i=docassemble.Example:test.yml'):
 g._login_user = SimpleNamespace(is_authenticated=True, active=True, social_id='test', id=2, has_role=lambda *roles: 'developer' in roles)
 g.playground_entries = entries
 runtime.authorize_reference('docassemble.Example:test.yml')
 if {broken!r}:
  try:
   import docassemble.Example
  except RuntimeError as error:
   assert str(error) == 'broken scratch'
  else:
   raise AssertionError('broken fixture did not execute on explicit load')
 else:
  import importlib.resources
  import docassemble.Example
  assert importlib.resources.files('docassemble.Example').joinpath('data/static/test.txt').read_text() == 'scratch resource'
  cached = docassemble.Example
  Path({str(scratch / 'active.json')!r}).write_text('{{}}')
  g.playground_entries = runtime.refresh()
  assert sys.modules['docassemble.Example'] is cached
  assert {str(site)!r} not in sys.path
  try:
   runtime.authorize_reference('docassemble.Example:test.yml')
  except Exception as error:
   assert error.code == 404
  else:
   raise AssertionError('removed cached scratch became public dispatch')
print('PASS locked-first namespaces, no startup import, context-free deny, resources and cache semantics')
'''
    env = dict(os.environ, DA_PLAYGROUND_OVERLAY_ENABLED='true', DA_PLAYGROUND_SITE=str(scratch),
               DA_PLAYGROUND_RUNTIME_VENV=str(locked.parents[2]), PYTHONPATH=str(WEB.parents[1]),
               PYTHONDONTWRITEBYTECODE='1')
    result = subprocess.run([sys.executable, '-c', code], check=False, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('broken', [False, True])
def test_playground_overlay_runtime_locked_first_no_startup_import_and_resources(tmp_path, legacy, broken):
    process(tmp_path, legacy=legacy, broken=broken)


def test_playground_overlay_attached_only_after_initialize_and_recovery_refused():
    source = (WEB / 'server.py').read_text()
    assert source.index('initialize(app)') < source.index('attach(app)')
    runtime = (WEB / 'packages/playground_overlay_runtime.py').read_text()
    assert 'if not managed_installation() or RECOVERY_MODE:' in runtime
    assert 'sys.path.extend(paths)' in runtime and 'sys.path.insert' not in runtime
    assert 'site.addsitedir' not in runtime
    startup = (WEB / 'startup.py').read_text()
    assert startup.index("if app.config['ENABLE_PLAYGROUND']:") < startup.index('import copy_playground_modules')


def test_playground_overlay_runtime_developer_error_releases_lock_no_notifications(tmp_path, monkeypatch):
    from types import ModuleType, SimpleNamespace
    package = ModuleType('docassemble.webapp.packages')
    package.__path__ = [str(WEB / 'packages')]
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.packages', package)
    from playground_overlay_fixture import load
    runtime = load('docassemble.webapp.packages.scratch_runtime_test', WEB / 'packages/playground_overlay_runtime.py')
    thread = SimpleNamespace(misc={'save_status': 0}, current_info={'session': 'session', 'yaml_filename': 'docassemble.Example:test.yml'})
    releases = []
    monkeypatch.setitem(sys.modules, 'docassemble.base.thread_context', SimpleNamespace(this_thread=thread))
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.lock', SimpleNamespace(release_lock=lambda *a: releases.append(a)))
    app = Flask(__name__)
    with app.test_request_context('/interview'):
        g._login_user = SimpleNamespace(is_authenticated=True, active=True, social_id='test', id=2, has_role=lambda *r: True)
        assert runtime.load_error(RuntimeError('core error')) is None
        g.playground_entry = {'owner': '2'}
        try:
            raise RuntimeError('<script>broken scratch</script>')
        except RuntimeError as error:
            html, status = runtime.load_error(error)
        assert status == 422
        assert '<script>broken' not in html and '&lt;script&gt;' in html
        assert releases == [('session', 'docassemble.Example:test.yml')]
    errors = (WEB / 'errors.py').read_text()
    assert errors.index('overlay_response = load_error') < errors.index('error_notification(the_error')


@pytest.mark.parametrize('identity,status', [('owner', 200), ('other', 403), ('admin', 200), ('anonymous', 403)])
@pytest.mark.parametrize('surface', ['import', 'dispatch'])
def test_runtime_owner_admin_anonymous_import_and_direct_dispatch(tmp_path, monkeypatch, identity, status, surface):
    import importlib
    from types import ModuleType, SimpleNamespace

    from playground_overlay_fixture import load
    package = ModuleType('docassemble.webapp.packages')
    package.__path__ = [str(WEB / 'packages')]
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.packages', package)
    runtime = load('docassemble.webapp.packages.authorization_test', WEB / 'packages/playground_overlay_runtime.py')
    site = tmp_path / 'site'
    with zipfile.ZipFile(wheel(tmp_path)) as archive:
        archive.extractall(site)
    entry = {'owner': '2', 'import_name': 'docassemble.Example', 'site': str(site)}
    runtime._active = {'docassemble-example': entry}
    monkeypatch.syspath_prepend(str(site))
    import docassemble
    monkeypatch.setattr(docassemble, '__path__', [*docassemble.__path__, str(site / 'docassemble')])
    monkeypatch.setattr(sys, 'meta_path', [runtime.ScratchImportGuard(), *sys.meta_path])
    monkeypatch.delitem(sys.modules, 'docassemble.Example', raising=False)
    app = Flask(__name__)
    @app.route('/load')
    def dispatch():
        g._login_user = SimpleNamespace(is_authenticated=identity != 'anonymous', active=True,
            social_id='test', id='3' if identity == 'other' else '2', has_role=lambda role: role == ('admin' if identity == 'admin' else 'developer'))
        g.playground_entries = runtime._active
        if surface == 'dispatch':
            runtime.authorize_reference('docassemble.Example:test.yml')
        else:
            importlib.import_module('docassemble.Example')
        return 'loaded'
    try:
        assert app.test_client().get('/load').status_code == status
    finally:
        sys.modules.pop('docassemble.Example', None)
