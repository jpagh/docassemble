"""Actual package-only blueprint HTTP/CSRF/authority, never legacy route imports."""
import io
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from flask import Flask, g
from flask_login import LoginManager, UserMixin
from flask_wtf.csrf import CSRFProtect
from playground_overlay_fixture import WEB, load, wheel


class User(UserMixin):
    def __init__(self, roles=('developer',), owner='2'):
        self.id = owner
        self.roles = roles
        self.active = True
        self.social_id = 'test'
        self.first_name = 'Fixture'
        self.email = 'fixture@example.invalid'
        self.timezone = 'UTC'
    def has_role(self, *roles):
        return any(role in self.roles for role in roles)


@pytest.fixture
def http(tmp_path, monkeypatch):
    package = ModuleType('docassemble.webapp.packages')
    package.__path__ = [str(WEB / 'packages')]
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.packages', package)
    csrf = CSRFProtect()
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.extensions', SimpleNamespace(csrf=csrf))
    config = {'enable playground': True, 'allow updates': True, 'developer can install': True}
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.config', SimpleNamespace(daconfig=config))
    app = Flask(__name__, template_folder=str(WEB / 'develop/templates'))
    app.config.update(TESTING=True, SECRET_KEY='test-csrf', WTF_CSRF_ENABLED=True)
    login = LoginManager(app)
    user = User()
    @login.user_loader
    def load_user(identifier):
        return user
    permissions = ['manage_packages']
    def api_verify(**kwargs):
        if __import__('flask').request.headers.get('X-API-Key') != 'test-key':
            return False
        g._login_user = user
        return True
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.api.helpers', SimpleNamespace(
        api_verify=api_verify, get_api_info=lambda *a, **k: {'permissions': permissions},
        get_api_key=lambda: 'test-key'))
    module = load('playground_http_adapter', WEB / 'develop/overlay.py')
    import importlib
    core = importlib.import_module('docassemble.webapp.packages.playground_overlay')
    root = tmp_path / 'scratch'
    root.mkdir(mode=0o700)
    monkeypatch.setenv('DA_PLAYGROUND_OVERLAY_ENABLED', 'true')
    monkeypatch.setenv('DA_PLAYGROUND_SITE', str(root))
    actual = core.configured_root
    monkeypatch.setattr(core, 'configured_root', lambda **kwargs: actual(owner_uid=os.getuid()))
    monkeypatch.setattr(module, 'definitions', lambda *a: ['Example'])
    monkeypatch.setattr(module, 'browser_response', lambda error=None, result=None, confirmation=None:
                        (__import__('flask').jsonify(error.payload if error else {'confirmation': confirmation, 'result': result}), error.status if error else 200))
    app.register_blueprint(module.playground_overlay_bp)
    csrf.init_app(app)
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = '2'
        session['_fresh'] = True
    return SimpleNamespace(client=client, core=core, module=module, root=root, user=user,
                           policy=config, permissions=permissions, app=app)


@pytest.mark.parametrize('path', ['/api/playground_overlay', '/createplaygroundpackage?package=Example&install=1'])
def test_playground_overlay_http_disabled_and_unconfigured_no_mutation(http, monkeypatch, path):
    monkeypatch.setenv('DA_PLAYGROUND_OVERLAY_ENABLED', 'false')
    response = http.client.get(path, headers={'X-API-Key': 'test-key'})
    assert response.status_code == 409
    assert response.json['code'] == 'playground_overlay_disabled'
    monkeypatch.setenv('DA_PLAYGROUND_OVERLAY_ENABLED', 'true')
    monkeypatch.setenv('DA_PLAYGROUND_SITE', '')
    response = http.client.get(path, headers={'X-API-Key': 'test-key'})
    assert response.status_code == 409 and response.json['code'] == 'playground_overlay_unconfigured'
    assert list(http.root.iterdir()) == []


def test_playground_overlay_http_old_get_confirmation_never_installs(http, monkeypatch):
    monkeypatch.setattr(http.core.Overlay, 'install', lambda *a, **k: pytest.fail('GET mutated scratch'))
    response = http.client.get('/createplaygroundpackage?package=Example&install=1')
    assert response.status_code == 200
    assert response.json['confirmation'] == 'Example'
    assert list(http.root.iterdir()) == []


@pytest.mark.parametrize('field', ['restart', 'pypi', 'github', 'pip', 'url', 'idempotency_key', 'candidate_id', 'user_id', 'install_also'])
def test_playground_overlay_http_refuses_legacy_and_managed_fields(http, field):
    response = http.client.post('/api/playground_overlay', json={'package': 'Example', field: 'x'}, headers={'X-API-Key': 'test-key'})
    assert response.status_code == 409 and response.json['code'] == 'playground_unsupported_operation'
    assert list(http.root.iterdir()) == []


@pytest.mark.parametrize('failure', ['role', 'inactive', 'policy', 'developer_can_install', 'read_only_key', 'no_key'])
def test_playground_overlay_http_explicit_authority_and_api_key_permissions(http, failure):
    if failure == 'role':
        http.user.roles = ('user',)
    elif failure == 'inactive':
        http.user.active = False
    elif failure == 'policy':
        http.policy['allow updates'] = False
    elif failure == 'developer_can_install':
        http.policy['developer can install'] = False
    elif failure == 'read_only_key':
        http.permissions[:] = ['read_packages']
    headers = {} if failure == 'no_key' else {'X-API-Key': 'test-key'}
    response = http.client.post('/api/playground_overlay', json={'package': 'Example'}, headers=headers)
    assert response.status_code == 403 and response.json['code'] == 'playground_forbidden'
    assert list(http.root.iterdir()) == []


def test_playground_overlay_http_browser_csrf_and_api_upload(http, tmp_path, monkeypatch):
    assert http.client.post('/playgroundpackages', data={'action': 'install', 'package': 'Example'}).status_code == 400
    calls = []
    def install(self, source, owner, project):
        calls.append((Path(source).read_bytes(), owner, project, Path(source)))
        return {'kind': 'playground-overlay', 'package': 'docassemble-example', 'status': 'installed', 'warnings': ['Dependencies ignored'], 'operator_restart_required': False}
    monkeypatch.setattr(http.core.Overlay, 'install', install)
    source = wheel(tmp_path)
    response = http.client.post('/api/playground_overlay', data={'uploadfile': (io.BytesIO(source.read_bytes()), source.name)}, headers={'X-API-Key': 'test-key'})
    assert response.status_code == 200 and response.json['kind'] == 'playground-overlay'
    assert calls[0][:3] == (source.read_bytes(), '2', 'default')
    assert http.root in calls[0][3].parents
    assert not calls[0][3].exists()
    assert list((http.root / '.staging').iterdir()) == []


def test_playground_overlay_rendered_csrf_upload_accepts_uv_target_control_lock(http, tmp_path, monkeypatch):
    import re
    import zipfile
    from jinja2 import ChoiceLoader, DictLoader
    rendered = load('rendered_overlay_upload', WEB / 'develop/overlay.py')
    monkeypatch.setattr(rendered, 'definitions', lambda *_: [])
    monkeypatch.setattr(http.module, 'browser_response', rendered.browser_response)
    http.app.jinja_loader = ChoiceLoader([http.app.jinja_loader,
        DictLoader({'base_templates/base.html': '{% block main %}{% endblock %}'})])
    monkeypatch.setattr(http.core, 'UV', Path('/usr/bin/true'))
    def command(self, argv, workspace, deadline):
        if '--version' in argv:
            return 'uv 0.12.21\n'
        target = Path(argv[argv.index('--target') + 1])
        with zipfile.ZipFile(argv[-1]) as archive:
            archive.extractall(target)
        (target / '.lock').touch()  # Exact non-payload file created by pinned uv.
        return ''
    monkeypatch.setattr(http.core.Overlay, 'command', command)
    reply = http.client.get('/createplaygroundpackage?package=Example&install=1')
    assert reply.status_code == 200
    token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', reply.data.decode()).group(1)
    source = wheel(tmp_path)
    reply = http.client.post('/playgroundpackages', data={'action': 'upload', 'csrf_token': token,
        'uploadfile': (io.BytesIO(source.read_bytes()), source.name)})
    assert reply.status_code == 200, reply.data.decode()
    assert b'docassemble-example: installed' in reply.data
    entry = http.core.Overlay().catalog()['docassemble-example']
    assert entry['owner'] == '2'
    assert not (http.root / 'packages' / entry['slot'] / 'site' / '.lock').exists()


def test_playground_overlay_http_read_key_and_non_owner_removal(http):
    http.permissions[:] = ['read_packages']
    assert http.client.get('/api/playground_overlay', headers={'X-API-Key': 'test-key'}).status_code == 200
    http.permissions[:] = ['manage_packages']
    instance = http.core.Overlay()
    instance.save_catalog({'docassemble-example': {'name': 'docassemble-example', 'import_name': 'docassemble.Example', 'owner': '3', 'project': 'default', 'slot': 'a' * 32}})
    response = http.client.delete('/api/playground_overlay', json={'package': 'docassemble-example'}, headers={'X-API-Key': 'test-key'})
    assert response.status_code == 403
    assert instance.catalog()
    http.user.roles = ('admin',)
    assert http.client.delete('/api/playground_overlay', json={'package': 'docassemble-example'}, headers={'X-API-Key': 'test-key'}).status_code == 200
    assert instance.catalog() == {}


def test_playground_overlay_http_refuses_multiple_sources(http, tmp_path):
    source = wheel(tmp_path)
    response = http.client.post('/api/playground_overlay', data={'package': 'Example', 'uploadfile': (io.BytesIO(source.read_bytes()), source.name)}, headers={'X-API-Key': 'test-key'})
    assert response.status_code == 400


def test_playground_overlay_http_409_payload_identical_for_developer_and_admin(http, tmp_path, monkeypatch):
    installed = {'name': 'docassemble.Example', 'version': '1.0', 'source': {'kind': 'registry'}}
    monkeypatch.setattr(http.core, 'installed_packages', lambda *a: {'docassemble-example': installed})
    source = wheel(tmp_path)
    replies = []
    for role in ('developer', 'admin'):
        http.user.roles = (role,)
        response = http.client.post('/api/playground_overlay', data={'uploadfile': (io.BytesIO(source.read_bytes()), source.name)}, headers={'X-API-Key': 'test-key'})
        assert response.status_code == 409
        replies.append(response.json)
    assert replies[0] == replies[1]
    assert replies[0]['installed'] == installed and replies[0]['resolution']['method'] == 'DELETE'


def test_playground_overlay_routes_separate_legacy_disabled_registration(http):
    rules = [rule.rule for rule in http.app.url_map.iter_rules()]
    assert rules.count('/createplaygroundpackage') == 1
    assert '/api/playground_install' not in rules and '/playground' not in rules
    from playground_overlay_fixture import WEB
    source = (WEB / 'app_initialize.py').read_text()
    assert "if the_app.config['ENABLE_PLAYGROUND']:" in source
    assert 'playground_overlay_bp' in source


def test_playground_overlay_http_refuses_before_multipart_parse(http, monkeypatch):
    from flask.wrappers import Request
    monkeypatch.setenv('DA_PLAYGROUND_OVERLAY_ENABLED', 'false')
    monkeypatch.setattr(Request, '_load_form_data', lambda self: pytest.fail('disabled upload parsed'))
    response = http.client.post('/playgroundpackages', data={'action': 'upload', 'uploadfile': (io.BytesIO(b'x' * 600000), 'upload.zip')})
    assert response.status_code == 409 and response.json['code'] == 'playground_overlay_disabled'
    assert list(http.root.iterdir()) == []


def test_playground_overlay_http_upload_limit_is_local_developer_error(http):
    http.app.config['MAX_CONTENT_LENGTH'] = 100
    response = http.client.post('/api/playground_overlay', data=b'x' * 101, content_type='multipart/form-data; boundary=fixture')
    assert response.status_code == 413
    assert response.json['code'] == 'playground_invalid_archive'
    assert list(http.root.iterdir()) == []


def test_managed_setup_registration_dispatch_and_startup_forbid_legacy(http, monkeypatch):
    import ast

    from playground_overlay_fixture import ROOT
    fixture = load('managed_legacy_tripwire_fixture', ROOT / 'uv-experiment/preparation/playground_fixture.py')
    def forbidden(*args, **kwargs):
        pytest.fail('legacy writer/registration reached')
    def body(path, name):
        return next(node.body for node in ast.parse((WEB / path).read_text()).body
                    if isinstance(node, ast.FunctionDef) and node.name == name)
    app = Flask('managed-registration')
    app.config.update(SECRET_KEY='test', WTF_CSRF_ENABLED=False)
    namespace = {'app': app, 'daconfig': {'enable playground': True, 'allow updates': True},
                 'RECOVERY_MODE': False, 'managed_installation': lambda: True}
    setup = body('setup.py', 'init_app')
    start = next(i for i, node in enumerate(setup) if isinstance(node, ast.Assign) and
                 "ENABLE_PLAYGROUND" in ast.unparse(node.targets))
    end = next(i for i, node in enumerate(setup[start:], start) if isinstance(node, ast.If) and
               ast.unparse(node.test) == 'managed_installation()')
    # Execute the real policy defaults AND managed override, not test-set false.
    exec(compile(ast.Module(body=setup[start:end + 1], type_ignores=[]), 'setup.py', 'exec'), namespace)  # noqa: S102 - trusted setup AST
    assert all(app.config[key] is False for key in ('ENABLE_PLAYGROUND', 'ALLOW_UPDATES', 'ALLOW_RESTARTING'))
    namespace.update(the_app=app, pm=SimpleNamespace(register=forbidden))
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.develop.overlay', SimpleNamespace(playground_overlay_bp=http.module.playground_overlay_bp))
    from flask import Blueprint
    legacy_blueprint = Blueprint('develop', __name__)
    legacy_blueprint.record_once(lambda state: forbidden())
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.develop', SimpleNamespace(develop_bp=legacy_blueprint))
    for name in ('views', 'api', 'hooks', 'helpers'):
        monkeypatch.setitem(sys.modules, 'docassemble.webapp.develop.' + name, SimpleNamespace(copy_playground_modules=forbidden))
    import builtins
    importing = builtins.__import__
    def import_without_legacy(name, *args, **kwargs):
        if name in {'docassemble.webapp.develop.' + suffix for suffix in ('views', 'api', 'hooks', 'helpers')}:
            forbidden()
        return importing(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', import_without_legacy)
    blocks = [node for node in body('app_initialize.py', 'init_app') if isinstance(node, ast.If) and
              any(isinstance(child, ast.Name) and child.id in ('playground_overlay_bp', 'develop_bp')
                  for child in ast.walk(node))]
    exec(compile(ast.Module(body=blocks, type_ignores=[]), 'app_initialize.py', 'exec'), namespace)  # noqa: S102 - trusted registration AST
    route = next(rule for rule in app.url_map.iter_rules() if rule.rule == '/createplaygroundpackage')
    assert route.endpoint == 'playground_overlay.create_package'
    assert not any(rule.endpoint.startswith('develop.') for rule in app.url_map.iter_rules())
    monkeypatch.setenv('DA_PLAYGROUND_OVERLAY_ENABLED', 'false')
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = '2'
    # Existing real login resolver; dispatch hits overlay refusal, never legacy.
    app.login_manager = http.app.login_manager
    response = client.get('/createplaygroundpackage?package=Example&install=1')
    assert response.status_code == 409
    legacy = {'managed_installation': lambda: True, 'setup_translation': forbidden,
              'fix_package_folder': forbidden, 'current_app': app}
    fixture.functions('docassemble_webapp/docassemble/webapp/develop/views.py', {'create_playground_package'}, legacy)
    with app.test_request_context('/createplaygroundpackage?package=Example&install=1'):
        assert legacy['create_playground_package']()[1] == 409
    startup = next(node for node in ast.walk(ast.parse((WEB / 'startup.py').read_text()))
                   if isinstance(node, ast.If) and any(isinstance(child, ast.Call) and
                       isinstance(child.func, ast.Name) and child.func.id == 'copy_playground_modules'
                       for child in ast.walk(node)))
    namespace.update(write_pypirc=forbidden, copy_playground_modules=forbidden, logmessage=forbidden)
    exec(compile(ast.Module(body=[startup], type_ignores=[]), 'startup.py', 'exec'), namespace)  # noqa: S102 - trusted startup AST


@pytest.mark.parametrize('package', [1, {}, [], False])
def test_playground_overlay_http_delete_malformed_identifier_is_developer_error(http, package):
    response = http.client.delete('/api/playground_overlay', json={'package': package}, headers={'X-API-Key': 'test-key'})
    assert response.status_code == 400


def test_playground_overlay_http_generated_source_only_writes_staging(http, tmp_path, monkeypatch):
    import builtins
    import json
    import zipfile

    import yaml
    from playground_overlay_fixture import ROOT
    fixture = load('http_source_fixture', ROOT / 'uv-experiment/preparation/playground_fixture.py')
    generated = fixture.generator(tmp_path / 'source-fixture')
    generated['directory_for'] = lambda area, project: getattr(area, 'directory', str(area))
    source = tmp_path / 'readonly-source'
    source.mkdir()
    selections = fixture.package_info(sources_files=['ml-example.json'])
    (source / 'docassemble.Example').write_text(yaml.safe_dump(selections))
    (source / 'ml-example.json').write_text('{"training": []}')
    before = {path.name: path.read_bytes() for path in source.iterdir()}
    monkeypatch.setattr(http.module, 'source_area', lambda owner, section: source)
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.files.savedfile', SimpleNamespace(make_package_zip=generated['make_package_zip'], cloud=None))
    calls = []
    def replay(scratch, owner, project, filename, finalize, *, source_directory, training_source, authority_used):
        authority_used.append('database')
        calls.append((owner, project, filename, finalize, source_directory))
        assert http.root in Path(source_directory).parents
        scratch.fix()
        scratch.write_as_json({'training': [{'independent': 'current', 'dependent': 'current'}]}, filename=filename, project=project)
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.ml.hooks', SimpleNamespace(write_ml_source=replay))
    actual_open = builtins.open
    actual_path_open = Path.open
    def check(path, mode):
        if any(flag in mode for flag in ('w', 'a', 'x', '+')):
            assert http.root in Path(path).resolve().parents, 'generator wrote outside overlay'
    def opening(path, mode='r', *args, **kwargs):
        check(path, mode)
        return actual_open(path, mode, *args, **kwargs)
    def path_opening(path, mode='r', *args, **kwargs):
        check(path, mode)
        return actual_path_open(path, mode, *args, **kwargs)
    monkeypatch.setattr(builtins, 'open', opening)
    monkeypatch.setattr(Path, 'open', path_opening)
    with http.app.test_request_context('/api/playground_overlay'):
        g._login_user = http.user
        with http.module.generated_source(http.core.Overlay(), '2', 'Example', 'default') as archive, zipfile.ZipFile(archive) as package:
            assert json.loads(package.read('docassemble-Example/docassemble/Example/data/sources/ml-example.json'))['training'][0]['dependent'] == 'current'
    assert calls and {path.name: path.read_bytes() for path in source.iterdir()} == before
    assert list((http.root / '.staging').iterdir()) == []


@pytest.mark.parametrize('project', ['3', '_', 'A_B', 'Alpha-Beta', '%', '*'])
def test_overlay_project_boundary_rejects_ambiguous_legacy_names(http, project):
    response = http.client.post('/api/playground_overlay', json={'package': 'Example', 'project': project}, headers={'X-API-Key': 'test-key'})
    assert response.status_code == 400


def test_overlay_ml_invalid_seed_returns_stable_422_without_paths(http, tmp_path, monkeypatch):

    import yaml
    from playground_overlay_fixture import ROOT
    fixture = load('invalid_seed_fixture', ROOT / 'uv-experiment/preparation/playground_fixture.py')
    generated = fixture.generator(tmp_path / 'source-fixture')
    source = tmp_path / 'owner2'
    source.mkdir()
    (source / 'docassemble.Example').write_text(yaml.safe_dump(fixture.package_info(sources_files=['ml-example.json'])))
    (source / 'ml-example.json').write_text('{invalid original training')
    before = (source / 'ml-example.json').read_bytes(), (source / 'ml-example.json').stat().st_mtime_ns
    monkeypatch.setattr(http.module, 'source_area', lambda owner, section: source if owner == '2' else pytest.fail('wrong owner'))
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.files.savedfile', SimpleNamespace(make_package_zip=generated['make_package_zip'], cloud=None))
    def replay(*args, training_source, **kwargs):
        assert training_source == []
        raise ValueError('Invalid seed /private/source')
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.ml.hooks', SimpleNamespace(write_ml_source=replay))
    response = http.client.post('/api/playground_overlay', json={'package': 'Example'}, headers={'X-API-Key': 'test-key'})
    assert response.status_code == 422
    assert response.json == {'kind': 'playground-overlay', 'code': 'playground_ml_state_ambiguous',
                             'message': 'Training source is missing or invalid; no package was installed.'}
    assert before == ((source / 'ml-example.json').read_bytes(), (source / 'ml-example.json').stat().st_mtime_ns)
    assert list((http.root / '.staging').iterdir()) == []
