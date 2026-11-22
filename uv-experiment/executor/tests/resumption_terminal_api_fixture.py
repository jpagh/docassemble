"""Real terminal API/authentication source bodies; SQLite and Redis-store double.

Unrelated webapp imports, encryption and login telemetry are external seams.
Authentication and permission/constraint policy are never replaced by success.
"""
import ast
import fnmatch
import json
import re
import sys
import uuid
from types import SimpleNamespace

from flask import Flask, current_app, g, request
from flask_login import LoginManager, UserMixin, current_user
from sqlalchemy import Boolean, Column, Integer, MetaData, Table, Text, select
from sqlalchemy.orm import joinedload, registry, relationship, scoped_session, sessionmaker

from docassemble.base.managed_preparation import Preparation, PreparationError
from docassemble.base.managed_json import json_response_payload
from playground_overlay_fixture import ROOT

API_KEY = 'Slice2TerminalCredential01234567'
assert len(API_KEY) == 32


def source_functions(path, names, namespace):
    tree = ast.parse((ROOT / path).read_bytes())
    nodes = [node for node in tree.body if (isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names) or
             (isinstance(node, ast.Assign) and any(isinstance(target, ast.Name) and target.id in names for target in node.targets))]
    found = {node.name for node in nodes if isinstance(node, (ast.FunctionDef, ast.ClassDef))}
    found |= {target.id for node in nodes if isinstance(node, ast.Assign) for target in node.targets if isinstance(target, ast.Name)}
    assert found == names
    for node in nodes:
        if isinstance(node, ast.FunctionDef):
            node.decorator_list = []
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ROOT / path), 'exec'), namespace)


def terminal_api_factory(engine, tables, monkeypatch):
    """Install external SQL user records once; apps may use a fresh file engine."""
    metadata = MetaData()
    users = Table('proof_user', metadata, Column('id', Integer, primary_key=True), Column('active', Boolean),
                  Column('social_id', Text))
    roles = Table('proof_role', metadata, Column('id', Integer, primary_key=True), Column('name', Text))
    membership = Table('proof_user_roles', metadata, Column('user_id', Integer), Column('role_id', Integer))
    metadata.create_all(engine)
    with engine.begin() as c:
        c.execute(users.insert(), {'id': 1, 'active': True, 'social_id': 'local$one'})
        c.execute(roles.insert(), {'id': 1, 'name': 'admin'})
        c.execute(membership.insert(), {'user_id': 1, 'role_id': 1})
    class User(UserMixin):
        email = 'one@example.invalid'
        def has_role(self, name): return any(role.name == name for role in self.roles)
        def can_do(self, permission): return permission in self.limits if self.limited_api else self.has_role('admin')
    class Role: pass
    mappings = registry()
    mappings.map_imperatively(Role, roles)
    mappings.map_imperatively(User, users, properties={'roles': relationship(Role, secondary=membership,
        primaryjoin=users.c.id == membership.c.user_id, secondaryjoin=roles.c.id == membership.c.role_id)})
    info = {'permissions': ['read_packages'], 'constraints': ['127.0.0.1'], 'method': 'ip', 'last_four': API_KEY[-4:]}
    records = {'da:apikey:userid:1:key:' + API_KEY + ':info': json.dumps(info).encode()}
    store = SimpleNamespace(keys=lambda pattern: [key.encode() for key in records if fnmatch.fnmatchcase(key, pattern)],
                            get=lambda key: records[key])

    def app_for(sql_engine):
        app = Flask(__name__)
        app.secret_key = 'disposable-source-test'
        app.config.update(ALLOW_UPDATES=False, DEVELOPER_CAN_INSTALL=False)
        LoginManager(app)
        sessions = scoped_session(sessionmaker(sql_engine))
        @app.teardown_request
        def close(_): sessions.remove()
        namespace = dict(json=json, re=re, request=request, current_app=current_app, g=g, current_user=current_user,
            select=select, UserModel=User, db=SimpleNamespace(session=sessions, joinedload=joinedload), r=store,
            encrypt_api_key=lambda value, secret: value, logmessage=lambda *args: None,
            get_requester_ip=lambda req: req.remote_addr, update_last_login=lambda user: None,
            this_thread=SimpleNamespace(), current_info=lambda **kwargs: {})
        source_functions('docassemble_webapp/docassemble/webapp/api/helpers.py',
            {'get_api_key', 'get_api_info', 'api_verify', 'api_record_constraints_allow'}, namespace)
        helpers = SimpleNamespace(**{name: namespace[name] for name in ('get_api_key', 'get_api_info', 'api_verify')})
        monkeypatch.setitem(sys.modules, 'docassemble.webapp.api.helpers', helpers)
        monkeypatch.setitem(sys.modules, 'docassemble.webapp.extensions', SimpleNamespace(db=SimpleNamespace(engine=sql_engine)))
        monkeypatch.setitem(sys.modules, 'docassemble.webapp.database', SimpleNamespace(dbtableprefix='proof_'))
        config = SimpleNamespace(allowed={})
        monkeypatch.setitem(sys.modules, 'docassemble.webapp.config', config)
        monkeypatch.setitem(sys.modules, 'docassemble.webapp', SimpleNamespace(config=config))
        # _service's API permission closure and PreviewAuthorizer execute unchanged.
        # External construction chooses SQLite Preparation, not experimental image
        # publication; no semantic permission or status body is substituted.
        def sqlite_preparation(engine, authorize, prefix):
            service = Preparation.__new__(Preparation)
            service.engine, service.tables, service.prefix, service.authorize = engine, tables, prefix, authorize
            return service
        managed = dict(os=SimpleNamespace(environ={}), ENVIRONMENT='DA_UV_MANAGED',
            managed_installation=lambda: True, Preparation=sqlite_preparation, PreparationError=PreparationError,
            json_response_payload=json_response_payload, Mapping=__import__('collections.abc', fromlist=['Mapping']).Mapping,
            table=__import__('sqlalchemy').table, column=__import__('sqlalchemy').column,
            select=select, Integer=Integer, Boolean=Boolean, Text=Text, re=re, uuid=uuid)
        source_functions('docassemble_webapp/docassemble/webapp/packages/managed.py',
            {'PreviewAuthorizer', '_service', 'preview_service', 'api_request', 'preview_request', 'validate_candidate_id', 'RESTART_REQUIRED'}, managed)
        monkeypatch.setitem(sys.modules, 'docassemble.webapp.packages.managed', SimpleNamespace(api_request=managed['api_request']))
        # Actual managed endpoint dispatch; legacy dependencies are unreachable.
        routes = {'__package__': 'docassemble.webapp.packages', 'managed_installation': lambda: True}
        source_functions('docassemble_webapp/docassemble/webapp/packages/api.py', {'api_package_update_status'}, routes)
        app.add_url_rule('/api/package_update_status', view_func=routes['api_package_update_status'])
        return app

    return SimpleNamespace(app_for=app_for, records=records, info=info, mappings=mappings)
