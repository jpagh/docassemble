"""Normal-image real HTTP/SQL/health/overlay proof; never Playground publication.

This phase is dispatched separately, not observed by RegistryBuilder. The managed
positive control runs in a separate fresh qualified container using only the
identical generated ZIP bytes, after the scratch slots have been removed.

Per-claim image/native-only/unasserted coverage is recorded in ticket 26. This
source does not claim image-level non-owner sessions, generation confirmation
POST, locked-first ordering or cold/same-host restore. All image assertions remain
unqualified until this runner and the unchanged 30-phase gate are executed.
"""
import argparse
from contextlib import ExitStack, nullcontext
import hashlib
import http.cookiejar
import json
from response_payload import json_response_payload
import os
import pwd
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from types import SimpleNamespace

from docassemble.base.managed_preparation import Preparation
from docassemble_executor.authority import MutationLock
from docassemble_executor.checkpoints import capture, verify_checkpoint
from docassemble_executor.inventory import (
    inspect_environment,
    inspect_material,
    verify_environment,
)
from docassemble_executor.managed_backup import verify_backup
from docassemble_executor.paths import ExecutorPaths
from image_bridge_proof import DESCRIPTOR, STORE, database
from playground_control_audit import read_audit
from playground_control_authority import AUDIT, IDENTITIES, assert_control_audit, assert_control_authority, assert_control_graph
from playground_control_handoff import ControlHandoff, STAGES, private_read, sha, source_sha256
from playground_control_readiness import capture_control_readiness, wait_for_control_ready
from playground_control_live import ControlLiveReader
from playground_control_restart import ControlRestartReader
from playground_browser_session import BrowserRedirects, authenticate_browser
from playground_fixture import author_info, generator, package_info
from playground_proof_timing import ControlTiming
from playground_runtime_quiescence import blocked, exclusive_runtime, restore_runtime, stop_durable_programs
from sqlalchemy import select, text

ROOT = Path('/tmp/playground-overlay-proof')
SITE = Path('/var/lib/docassemble/playground-site')
WITNESS = Path('/tmp/playground-root-witness')
WITNESS_FILE = None
TIMING = None
SESSION_CREDENTIALS = {}


def cleanup_session_credentials():
    if not SESSION_CREDENTIALS:
        return
    paths = ExecutorPaths.from_env()
    code = """import sys,json
from docassemble.webapp.server import application
from docassemble.webapp.api import helpers
from docassemble.webapp.utils.managed_api_keys import serialized_api_key_writer
ctx=application.app_context(); ctx.push()
names=json.load(sys.stdin)
@serialized_api_key_writer
def revoke():
    for redis_key in helpers.r.keys('da:apikey:userid:1:key:*:info'):
        info=json.loads(helpers.r.get(redis_key))
        if info.get('name') not in names:
            continue
        assert set(info)=={'name','method','constraints','permissions','last_four'}
        assert info['method']=='none' and info['constraints']==[]
        assert info['permissions']==names[info['name']]
        helpers.r.delete(redis_key)
        assert helpers.r.get(redis_key) is None
    for redis_key in helpers.r.keys('da:apikey:userid:1:key:*:info'):
        assert json.loads(helpers.r.get(redis_key)).get('name') not in names
revoke()
print('REVOKED')
"""
    result = subprocess.run(['da-executor', 'run-consumer', '--', str(paths.runtime_venv / 'bin/python'), '-c', code],
                            input=json.dumps(SESSION_CREDENTIALS), capture_output=True, text=True, timeout=45, check=False)
    assert result.returncode == 0 and result.stdout.strip() == 'REVOKED', 'normal proof credential cleanup unavailable'
    SESSION_CREDENTIALS.clear()


def timed(label):
    return TIMING.span(label) if TIMING is not None else nullcontext()


def breadcrumb(label, *, success=None):
    if TIMING is not None:
        TIMING.record(label, success=success)


def save(name, data):
    (ROOT / name).write_text(json.dumps(json_response_payload(data), indent=2, sort_keys=True, default=str))


def run(argv):
    result = subprocess.run(argv, check=False, capture_output=True, text=True, timeout=600)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def health(request):
    assert request('/health_check?ready=1')[0] == 200
    code, payload = request('/status.json')
    assert code == 200 and json.loads(payload)['normal_ready'] is True
    return json.loads(payload)


def redacted_body(payload):
    """Keep only fixed refusal codes; HTML/JSON may contain arbitrary secrets."""
    codes = {'playground_overlay_disabled', 'playground_overlay_unconfigured',
             'playground_forbidden', 'playground_csrf_rejected', 'playground_invalid_request',
             'playground_invalid_archive', 'playground_unsupported_operation',
             'playground_unsupported_payload', 'playground_install_failed',
             'playground_tooling_unavailable', 'playground_module_conflict',
             'playground_owner_conflict', 'playground_catalog_invalid',
             'playground_source_unavailable', 'playground_ml_state_ambiguous'}
    try:
        body = json.loads(payload)
        code = body.get('code') if isinstance(body, dict) else None
    except (ValueError, TypeError):
        match = re.search(r'<strong>([^<]+)</strong>', payload)
        code = match.group(1) if match else None
    return json.dumps({'code': code if isinstance(code, str) and code in codes else '[redacted]',
                       'body': '[redacted]'})


def require_upload_response(stage, endpoint, response):
    code, payload = response
    assert code == 200, json.dumps({'stage': stage, 'endpoint': endpoint, 'status': code,
                                   'body': redacted_body(payload)})


def session(paths, *, backend=False, browser=True):
    base = 'http://127.0.0.1' + (':' + str(paths.backend_port) if backend else '')
    redirects = BrowserRedirects(base)
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), redirects)
    def request(path, data=None, *, method=None, key=None, form=False, upload=None, uploadfield='uploadfile', timeout=125, max_bytes=None):
        headers = {}
        if key:
            headers['X-API-Key'] = key
        encoded = None
        if upload:
            boundary = uuid.uuid4().hex
            chunks = []
            for name, value in (data or {}).items():
                chunks.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
            chunks += [f'--{boundary}\r\nContent-Disposition: form-data; name="{uploadfield}"; filename="{upload.name}"\r\nContent-Type: application/zip\r\n\r\n'.encode(), upload.read_bytes(), f'\r\n--{boundary}--\r\n'.encode()]
            encoded = b''.join(chunks)
            headers['Content-Type'] = 'multipart/form-data; boundary=' + boundary
        elif data is not None:
            encoded = urllib.parse.urlencode(data).encode() if form else json.dumps(data).encode()
            headers['Content-Type'] = 'application/x-www-form-urlencoded' if form else 'application/json'
        redirects.hops.clear()
        req = urllib.request.Request(base + path, data=encoded, method=method, headers=headers)
        try:
            response = opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            body = response.read() if max_bytes is None else response.read(max_bytes + 1)
            assert max_bytes is None or len(body) <= max_bytes, 'control HTTP response exceeds bound'
            result = response.code, body.decode()
            terminal_path = urllib.parse.urlsplit(response.geturl()).path
        initial = {'path': urllib.parse.urlsplit(path).path, 'method': req.get_method(),
                   'status': redirects.hops[0]['status'] if redirects.hops else result[0]}
        terminal = {'path': terminal_path, 'method': redirects.hops[-1]['next_method'] if redirects.hops else req.get_method(),
                    'status': result[0]}
        request.last_response = {'initial': initial, 'terminal': terminal}
        # Do not retain request credentials or CSRF tokens.
        with (ROOT / 'http.log').open('a') as log:
            log.write(json.dumps({'path': urllib.parse.urlsplit(path).path,
                                  'method': method or ('POST' if data is not None or upload else 'GET'),
                                  'status': result[0], 'initial': initial, 'terminal': terminal,
                                  'body': redacted_body(result[1])}) + '\n')
        return result
    if browser:
        try:
            authenticate_browser(request, base)
        except Exception:
            breadcrumb('sign-in-post', success=False)
            raise
        breadcrumb('sign-in-post', success=True)
    write_name, read_name = 'scratch-proof-' + uuid.uuid4().hex, 'scratch-read-' + uuid.uuid4().hex
    SESSION_CREDENTIALS.update({write_name: ['manage_packages', 'read_packages'], read_name: ['read_packages']})
    key_code = ('from docassemble.webapp.server import application; from docassemble.webapp.api.helpers import add_api_key; '
                'ctx=application.app_context(); ctx.push(); '
                'print("PROOF_KEY="+add_api_key(1,' + repr(write_name) + ',"none",[],permissions=["manage_packages","read_packages"])); '
                'print("READ_KEY="+add_api_key(1,' + repr(read_name) + ',"none",[],permissions=["read_packages"]))')
    output = run(['da-executor', 'run-consumer', '--', str(paths.runtime_venv / 'bin/python'), '-c', key_code])
    key = output.split('PROOF_KEY=')[1].splitlines()[0]
    read = output.split('READ_KEY=')[1].splitlines()[0]
    assert all(re.fullmatch('[A-Za-z0-9]{32}', value) for value in (key, read)), 'normal proof credential unavailable'
    return request, key, read


def snapshot(engine, prefix, paths, service, purpose='final'):
    with timed('snapshot-' + purpose + '-all'):
        with timed('snapshot-' + purpose + '-rows'):
            with engine.connect() as connection:
                rows = {name: [dict(row) for row in connection.execute(select(table)).mappings()]
                        for name, table in service.tables.items()}
                rows['Package'] = [dict(row) for row in connection.execute(text('SELECT * FROM ' + prefix + 'package')).mappings()]
                rows['PackageAuth'] = [dict(row) for row in connection.execute(text('SELECT * FROM ' + prefix + 'package_auth')).mappings()]
        with timed('snapshot-' + purpose + '-bundles'):
            bundles = {str(path): hashlib.sha256(path.read_bytes()).hexdigest() for path in paths.bundles_dir.rglob('*') if path.is_file()}
        with timed('snapshot-' + purpose + '-inventory'):
            inventory = inspect_environment(paths.runtime_venv)
        with timed('snapshot-' + purpose + '-material'):
            material = inspect_material(paths.runtime_venv)
        with timed('snapshot-' + purpose + '-manifest'):
            manifest = paths.manifest_file.read_text()
        with timed('snapshot-' + purpose + '-audit'):
            audit = read_audit(AUDIT).decode()
        return {'rows': rows, 'inventory': inventory, 'material': material, 'bundle_hashes': bundles,
                'manifest': manifest, 'managed_audit': audit}


def assert_no_overlay_state():
    assert not any(SITE.iterdir()), 'fresh independent managed control must have no overlay state'


QUALIFIED_OVERLAY = 'docassemble-qualified26'


def assert_bundle_excludes_qualified_overlay(directory):
    assert directory.is_dir(), 'retained managed bundle missing'
    assert not any('qualified26' in path.relative_to(directory).as_posix().lower() for path in directory.rglob('*'))
    for name in ('pyproject.toml', 'uv.lock', 'inventory.json', 'installed-material.json', 'manifest.json'):
        path = directory / name
        if path.is_file():
            assert 'qualified26' not in path.read_text().lower(), 'overlay entered retained managed bundle'


def assert_qualified_overlay_isolated(paths, expected_catalog, published_bundle=None):
    assert set(expected_catalog) == {QUALIFIED_OVERLAY}
    entry = expected_catalog[QUALIFIED_OVERLAY]
    assert entry['owner'] == '1' and entry['import_name'] == 'docassemble.Qualified26'
    assert re.fullmatch('[0-9a-f]{32}', entry['slot'])
    assert json.loads((SITE / 'active.json').read_text()) == expected_catalog, 'qualified overlay catalog/slot changed'
    assert QUALIFIED_OVERLAY not in inspect_environment(paths.runtime_venv), 'overlay promoted into managed inventory'
    assert 'qualified26' not in json.dumps(inspect_material(paths.runtime_venv)).lower(), 'overlay promoted into managed material'
    assert 'qualified26' not in paths.manifest_file.read_text().lower(), 'overlay entered managed manifest'
    for bundle in paths.bundles_dir.iterdir():
        if bundle.is_dir():
            assert_bundle_excludes_qualified_overlay(bundle)
    if published_bundle is not None:
        assert QUALIFIED_OVERLAY not in published_bundle['inventory'], 'overlay entered published bundle inventory'
        assert 'qualified26' not in json.dumps(published_bundle).lower(), 'overlay entered published bundle'
        assert_bundle_excludes_qualified_overlay(STORE / published_bundle['digest'])


def assert_qualified_overlay_surface(request):
    assert request('/packagestatic/docassemble.Qualified26/test.txt') == (200, 'qualified scratch resource')
    assert request('/interview?i=docassemble.Qualified26:test.yml')[0] == 200
    health(request)


def install_qualified_overlay(paths, engine, prefix, service, request, key):
    assert os.environ.get('DA_PLAYGROUND_OVERLAY_ENABLED') == 'true'
    assert_no_overlay_state()
    before = snapshot(engine, prefix, paths, service, 'overlay-before')
    generated = generator(ROOT / 'qualified-source')
    (generated['SavedFile'](1, True, 'playground') / 'test.yml').write_text(
        '---\nmandatory: true\nquestion: Qualified overlay works\n')
    (generated['SavedFile'](1, True, 'playgroundstatic') / 'test.txt').write_text('qualified scratch resource')
    info = package_info(interview_files=['test.yml'], static_files=['test.txt'])
    archive = ROOT / 'Qualified26.zip'
    with generated['make_package_zip']('Qualified26', info, author_info(), 'UTC', strict=True) as source:
        archive.write_bytes(Path(source.name).read_bytes())
    code, payload = request('/api/playground_overlay', upload=archive, key=key)
    require_upload_response('qualified-overlay', '/api/playground_overlay', (code, payload))
    installed = json.loads(payload)
    assert installed['kind'] == 'playground-overlay' and installed['status'] == 'installed'
    catalog = json.loads((SITE / 'active.json').read_text())
    assert_qualified_overlay_isolated(paths, catalog)
    assert_qualified_overlay_surface(request)
    assert snapshot(engine, prefix, paths, service, 'overlay-after') == before, 'qualified overlay changed managed snapshot'
    save('qualified-overlay-result.json', {'passed': True, 'catalog': catalog, 'managed_unchanged': True,
                                          'interview_static_resolved': True, 'no_promotion': True})
    return catalog


def assert_qualified_disabled_ingress(paths, request, key):
    assert_no_overlay_state()
    assert request('/api/playground_overlay', {'package': 'Example'}, key=key) == request(
        '/unknown-playground-route', data={'package': 'Example'}, key=key)
    assert request('/api/playground_overlay', {'package': 'Example'}, key=key) == (
        403, 'unsupported experimental image-bridge route')
    backend, _, _ = session(paths, backend=True, browser=False)
    inner_code, inner_payload = backend('/api/playground_overlay', {'package': 'Example'}, key=key)
    assert inner_code == 409 and json.loads(inner_payload)['code'] == 'playground_overlay_disabled'
    for path in ('/api/playground_install', '/playground', '/restart', '/playgroundmodules'):
        assert request(path)[0] in (403, 404, 409)


def control_preparation_command():
    # ZIP ingress requires the real privileged copier before the worker drops
    # authority. The registry-only runuser helper cannot attest its destination.
    return [sys.executable, '-m', 'docassemble_executor.preparation_poller', '--store', str(STORE),
            '--image-baseline', str(DESCRIPTOR), '--artifact-root', os.environ['DA_EXECUTOR_ARTIFACT_ROOT'], '--once']


def assert_published_fence(paths):
    assert os.environ.get('DA_QUALIFIED_IMAGE_BASELINE') == str(DESCRIPTOR) and DESCRIPTOR.is_file()
    assert not os.environ.get('DA_DURABLE_WORK_STORE')
    def response(path):
        try:
            result = urllib.request.urlopen('http://127.0.0.1' + path, timeout=15)
        except urllib.error.HTTPError as error:
            result = error
        return result.code, result.read().decode()
    code, body = response('/status.json')
    status = json.loads(body)
    assert code == 200 and status['mode'] == 'maintenance' and status['normal_ready'] is False
    assert status['reconciliation'] == 'observed-maintenance' and status['local_receipt_bound'] is False
    assert status['detail'] == 'published DB intent reconciled; runtime restart/apply/recovery remains fenced'
    assert response('/health_check?ready=1')[0] == 400
    assert response('/api/package')[0] == 503
    assert not (paths.run_dir / 'ready').exists() and not (paths.run_dir / 'web-normal.pid').exists()
    save('fence-result.json', {'passed': True, 'mode': status['mode'], 'normal_ready': status['normal_ready'],
                             'reconciliation': status['reconciliation'], 'local_receipt_bound': status['local_receipt_bound'],
                             'detail': status['detail'], 'no_web_authority': True})



def assert_checkpoint_overlay_exclusion(document, managed_document, published_bundle):
    for manifest in (document, managed_document):
        assert 'playground-site' not in json.dumps(manifest)
        assert not any('qualified26' in name.lower() or 'playground-site' in name for name in manifest['files'])
        # Source paths are real capture metadata; check the configured root rather
        # than relying on either distribution's spelling in an object filename.
        sources = [row['source'] for row in manifest['files'].values()] + list(manifest.get('directories', {}))
        for recorded_source in sources:
            source = Path(recorded_source).resolve()
            assert source != SITE.resolve() and SITE.resolve() not in source.parents
    # Retained bundles belong to the managed backup, not uploads/config objects.
    retained = 'retained/' + published_bundle['digest'] + '/'
    assert retained + 'inventory.json' in managed_document['files'], 'managed retained bundle omitted from checkpoint'
    assert any(name.startswith(retained) and name.endswith('.whl') and
               'docassemble-scratch26' in name.lower().replace('_', '-') for name in managed_document['files']), 'managed Scratch26 wheel omitted from checkpoint'


def qualified_checkpoint(engine, prefix, paths, service, request, published_bundle, expected, key):
    breadcrumb('checkpoint-entry')  # Must precede even the first snapshot read.
    before = snapshot(engine, prefix, paths, service, 'checkpoint-before')
    with timed('checkpoint-state'):
        with engine.connect() as connection:
            state = connection.execute(select(service.tables['environment_state'])).mappings().one()
    assert state['desired_revision_id'] == expected['applied']['revision_id'], 'checkpoint desired revision changed'
    attempt = str(uuid.uuid4())
    claim = SimpleNamespace(attempt_id=attempt, identity={'attempt_id': attempt},
                            pre_change={'runtime': {'kind': 'normal', 'revision_id': state['desired_revision_id'], 'inventory': before['inventory']}})
    # PID 1 normal service checks briefly hold mutation authority; wait before
    # changing admission or draining roles.
    with timed('checkpoint-lock'), MutationLock(paths.state_dir, wait_seconds=60):
        # Context entry includes initial holder diagnostics AND the existing drain.
        # End is emitted only when exclusive_runtime has actually yielded.
        with ExitStack() as runtime:
            with timed('checkpoint-drain-diagnostics'):
                runtime.enter_context(exclusive_runtime(paths, ROOT, 'control-checkpoint'))
            with timed('checkpoint-capture'):
                assert_control_graph(engine, prefix, paths, service, expected['applied'], expected)
                capture(service, paths, claim, store=STORE, baseline=DESCRIPTOR, inputs={},
                        artifact_roots=[Path(os.environ['DA_MANAGED_ARTIFACT_ROOT']), Path(os.environ['DA_EXECUTOR_ARTIFACT_ROOT'])])
        markers = list((paths.da_root / 'backup/checkpoints').glob('*' + attempt + '*/*checkpoint.json'))
        assert len(markers) == 1
        directory = markers[0].parent
        with timed('checkpoint-verify'):
            document = verify_checkpoint(directory, prefix)
        with timed('checkpoint-managed-verify'):
            managed_document = verify_backup(directory / 'database', directory / 'database.managed', prefix)
        with timed('checkpoint-audit'):
            assert_checkpoint_overlay_exclusion(document, managed_document, published_bundle)
            save('checkpoint-objects.json', document['files'])
            save('checkpoint-managed-objects.json', managed_document['files'])
        with timed('checkpoint-restore'):
            restore_runtime(paths, ROOT, 'control-checkpoint-restore')
    with timed('checkpoint-health'):
        health(request)
    after = snapshot(engine, prefix, paths, service, 'checkpoint-after')
    with timed('checkpoint-equality'):
        assert after == before, 'checkpoint changed managed snapshot'


def main(stage, handoff=None, *, live_reader=None, restart_reader=None):
    ROOT.mkdir(exist_ok=True)
    paths = ExecutorPaths.from_env()
    if stage == 'fence':
        assert_published_fence(paths)
        return
    if stage in ('disabled', 'unconfigured', 'unsafe', 'install', 'restart'):
        assert not os.environ.get('DA_QUALIFIED_IMAGE_BASELINE') and not DESCRIPTOR.exists()
        assert not os.environ.get('DA_DURABLE_WORK_STORE')
    else:
        assert os.environ.get('DA_QUALIFIED_IMAGE_BASELINE') == str(DESCRIPTOR) and DESCRIPTOR.is_file()
        if stage == 'qualified-disabled':
            assert not os.environ.get('DA_DURABLE_WORK_STORE')
        else:
            assert os.environ.get('DA_DURABLE_WORK_STORE') == str(STORE)
    if stage == 'control':
        with timed('readiness'):
            capture_control_readiness(paths, ROOT, 'before-stop')
            stop_durable_programs(paths, ROOT, 'control-initial-durable')
            wait_for_control_ready(paths, ROOT)
    engine, prefix = database()
    service = Preparation(engine, lambda *_: True, prefix)
    request, key, read = (session(paths, browser=False) if stage == 'qualified-disabled' else session(paths))
    if stage != 'control-checkpoint':
        before = snapshot(engine, prefix, paths, service, 'baseline')
        with timed('baseline-save'):
            save(stage + '-baseline.json', before)
        if stage != 'qualified-disabled':
            baseline_health = health(request)
    if stage in ('control-checkpoint', 'control-restart'):
        proof = handoff.previous['proof']
        expected = proof['authority']
        overlay_catalog = proof['overlay_catalog']
        if stage == 'control-checkpoint':
            with timed('handoff-readback'):
                applied, baseline_health = control_readback(engine, prefix, paths, service, request, key, handoff, proof)
            with timed('post-applied-isolation'):
                assert_qualified_overlay_isolated(paths, overlay_catalog, expected['published_bundle'])
            with timed('post-applied-surface'):
                assert_qualified_overlay_surface(request)
            qualified_checkpoint(engine, prefix, paths, service, request, expected['published_bundle'], expected, key)
            with timed('post-checkpoint-isolation'):
                assert_qualified_overlay_isolated(paths, overlay_catalog, expected['published_bundle'])
            with timed('post-checkpoint-surface'):
                assert_qualified_overlay_surface(request)
            with timed('handoff-readback'):
                applied, _ = control_readback(engine, prefix, paths, service, request, key, handoff, proof)
            result = {'passed': True, 'same_bytes_sha256': handoff.binding['zip_sha256'],
                      'candidate': applied['candidate_id'], 'request_id': applied['request_id'], 'applied': applied,
                      'requesting_actor': '1', 'no_promotion': True, 'attempt_ids': expected['attempt_ids'],
                      'overlay_catalog': overlay_catalog, 'published_bundle': expected['published_bundle'],
                      'managed_audit_sha256': expected['managed_audit_sha256']}
            return proof, 'control-result.json', result
        def outer_checks():
            assert_qualified_overlay_isolated(paths, overlay_catalog, expected['published_bundle'])
            assert_qualified_overlay_surface(restart_reader.bounded_request)
        with timed('handoff-readback'):
            applied, _ = restart_reader.readback(engine, prefix, service, request, key, outer_checks=outer_checks)
        with timed('handoff-readback'):
            fresh_applied, fresh_status = restart_reader.readback(
                engine, prefix, service, request, key, outer_checks=outer_checks)
        for field in IDENTITIES:
            assert fresh_applied[field] == applied[field], 'control restart terminal identity changed: ' + field
        return proof, 'control-resumption-result.json', {'passed': True, 'applied': fresh_applied, 'no_reapply': True,
                                                        'no_promotion': True, 'overlay_catalog': overlay_catalog,
                                                        'reconciliation': fresh_status['reconciliation'],
                                                        'first_resumption_capture': 'deferred-not-asserted'}
    if stage in ('disabled', 'unconfigured', 'unsafe'):
        for path, kwargs in (('/createplaygroundpackage?package=Example&install=1', {}),
                             ('/api/playground_overlay', {'data': {'package': 'Example'}, 'key': key})):
            code, payload = request(path, **kwargs)
            assert code == 409, payload
            expected = 'playground_overlay_disabled' if stage == 'disabled' else 'playground_overlay_unconfigured'
            if path.startswith('/createplaygroundpackage'):
                assert expected in payload
            else:
                assert json.loads(payload)['code'] == expected
        assert snapshot(engine, prefix, paths, service) == before
        assert health(request) == baseline_health
        assert WITNESS_FILE.read_text() == ''
        save(stage + '-result.json', {'passed': True, 'managed_unchanged': True, 'no_subprocess': True})
        return
    if stage == 'qualified-disabled':
        assert_qualified_disabled_ingress(paths, request, key)
        assert snapshot(engine, prefix, paths, service) == before
        save('qualified-disabled-result.json', {'passed': True, 'managed_unchanged': True})
        return
    if stage == 'control':
        from docassemble_executor.supervision import supervisor_command
        durable = supervisor_command(paths, ['status', 'durable-preparation', 'durable-installation'])
        programs = {line.split()[0]: line.split()[1] for line in durable.stdout.splitlines()}
        assert programs == {'durable-preparation': 'STOPPED', 'durable-installation': 'STOPPED'}
        with timed('overlay-install'):
            overlay_catalog = install_qualified_overlay(paths, engine, prefix, service, request, key)
        archive = ROOT / 'Scratch26.zip'
        original = hashlib.sha256(archive.read_bytes()).hexdigest()
        assert original == handoff.binding['zip_sha256'], 'control input ZIP differs from runner'
        code, payload = request('/api/package', {'idempotency_key': '26-independent-management'}, key=key, upload=archive, uploadfield='zip')
        assert code == 202, payload
        submitted = json.loads(payload)
        candidate, request_id = submitted['candidate_id'], submitted['request_id']
        assert not submitted['approval_supported']
        os.environ['DA_PREPARATION_DATABASE_URL'] = engine.url.render_as_string(hide_password=False)
        with timed('preparation'):
            assert run(control_preparation_command()).strip() == 'ready'
        continuation = ['da-executor', 'run-consumer', '--', str(paths.runtime_venv / 'bin/python'), '-m',
                        'docassemble.webapp.packages.managed_requests', '--once', '--request-id', request_id]
        with timed('continuation-publish'):
            run(continuation)
        code, payload = request('/api/package_update_status?request_id=' + request_id, key=key)
        published = json.loads(payload)
        assert code == 200 and published['request_id'] == request_id and published['candidate_id'] == candidate
        assert published['state'] in ('applying', 'applied') and not published['approval_supported']
        assert published['publication'] == 'published' and published['result_digest']
        assert published['attempt_id'] and published['revision_id']
        with timed('poll-installation'):
            run([sys.executable, '-m', 'docassemble_executor.cli', 'poll-installation', '--store', str(STORE), '--baseline', str(DESCRIPTOR), '--once'])
        # Reconciliation uses the production exact terminal receipt, never GET or
        # an approval request. No second publication is possible for this request.
        with timed('continuation-reconcile'):
            run(continuation)
        code, payload = request('/api/package_update_status?request_id=' + request_id, key=key)
        applied = json.loads(payload)
        assert code == 200 and applied['request_id'] == request_id and applied['candidate_id'] == candidate
        assert applied['state'] == 'applied' and applied['terminal_outcome'] == 'applied-normal'
        assert not applied['approval_supported'] and applied['publication'] == 'published'
        for identity in ('result_digest', 'attempt_id', 'revision_id'):
            assert applied[identity] == published[identity]
        with engine.connect() as connection:
            change = connection.execute(select(service.tables['change_request']).where(
                service.tables['change_request'].c.id == request_id)).mappings().one()
            revision = connection.scalar(select(service.tables['revision'].c.snapshot).where(
                service.tables['revision'].c.id == applied['revision_id']))
            attempt = connection.scalar(select(service.tables['installation_attempt'].c.record).where(
                service.tables['installation_attempt'].c.id == applied['attempt_id']))
            assert change['actor_id'] == revision['publication']['approver_id'] == attempt['actor_id'] == '1'
            assert revision['publication']['result_digest'] == applied['result_digest']
        assert 'docassemble-scratch26' in inspect_environment(paths.runtime_venv)
        assert hashlib.sha256(archive.read_bytes()).hexdigest() == original
        assert original == handoff.binding['zip_sha256'], 'control original ZIP differs from runner'
        assert json.loads((SITE / 'active.json').read_text()) == overlay_catalog, 'control overlay catalog changed'
        with timed('handoff-readback'):
            authority, _ = assert_control_authority(engine, prefix, paths, service, request, key, request_id)
            assert authority['original_zip_sha256'] == original, 'control request used different ZIP bytes'
            health(request)
        return {'authority': authority, 'overlay_catalog': overlay_catalog}, None, None
    generated = generator(ROOT / 'source')
    missing = 'missing-playground-dependency-26==1'
    archives = {}
    for name, initializer, interview in (
            ('Scratch26', '__version__ = "1"\n', '---\nmandatory: true\nquestion: Scratch works\n'),
            ('Dependency26', '__version__ = "1"\n', '---\nmodules:\n  - docassemble.Dependency26.missing\n---\nmandatory: true\nquestion: Unreachable\n'),
            ('Broken26', 'raise RuntimeError("scratch initializer broke")\n', '---\nmodules:\n  - docassemble.Broken26\n---\nmandatory: true\nquestion: Unreachable\n'),
            ('ModuleBroken26', '__version__ = "1"\n', '---\nmodules:\n  - docassemble.ModuleBroken26.broken\n---\nmandatory: true\nquestion: Unreachable\n')):
        modules = generated['SavedFile'](1, True, 'playgroundmodules')
        questions = generated['SavedFile'](1, True, 'playground')
        static = generated['SavedFile'](1, True, 'playgroundstatic')
        (modules / 'missing.py').write_text('import missing_playground_dependency_26\n')
        (modules / 'broken.py').write_text('raise RuntimeError("scratch module broke")\n')
        (questions / 'test.yml').write_text(interview)
        (static / 'test.txt').write_text('scratch resource')
        info = package_info(dependencies=[] if name == 'Scratch26' else [missing], interview_files=['test.yml'], static_files=['test.txt'],
                            module_files=['missing.py'] if name == 'Dependency26' else ['broken.py'] if name == 'ModuleBroken26' else [])
        # Broken initializer is ordinary import-broken Python, still installable.
        with generated['make_package_zip'](name, info, author_info(), 'UTC', strict=True) as archive, zipfile.ZipFile(archive) as archive_zip:
            entries = {row.filename: archive_zip.read(row) for row in archive_zip.infolist() if not row.is_dir()}
        entries[f'docassemble-{name}/docassemble/{name}/__init__.py'] = initializer.encode()
        path = ROOT / (name + '.zip')
        if stage == 'restart' and path.exists():
            archives[name] = path
            continue
        with zipfile.ZipFile(path, 'w') as archive:
            for filename, content in entries.items():
                archive.writestr(filename, content)
        archives[name] = path
    if stage == 'install':
        assert request('/api/playground_overlay', {'package': 'Scratch26'}, key=read)[0] == 403
        assert request('/api/playground_overlay', {'package': 'Scratch26'})[0] == 403
        assert request('/playgroundpackages', {'action': 'install', 'package': 'Scratch26'}, form=True)[0] == 400
        # Actual browser CSRF-protected scratch upload; GET confirmation no mutation.
        code, html = request('/createplaygroundpackage?package=Scratch26&install=1')
        assert code == 200
        token = re.search(r'name="csrf_token"[^>]*value="([^"]+)"', html).group(1)
        require_upload_response(stage, '/playgroundpackages',
            request('/playgroundpackages', {'action': 'upload', 'csrf_token': token}, upload=archives['Scratch26']))
        for name in ('Dependency26', 'Broken26', 'ModuleBroken26'):
            code, payload = request('/api/playground_overlay', upload=archives[name], key=key)
            assert code == 200 and json.loads(payload)['kind'] == 'playground-overlay', payload
        assert request('/packagestatic/docassemble.Scratch26/test.txt')[0] == 200
        assert request('/interview?i=docassemble.Scratch26:test.yml')[0] == 200
        for name in ('Dependency26', 'Broken26', 'ModuleBroken26'):
            code, html = request('/interview?i=docassemble.' + name + ':test.yml')
            assert code == 422 and 'Playground package could not be loaded' in html, html
            health(request)
        catalog = json.loads((SITE / 'active.json').read_text())
        observations = [json.loads(line) for line in WITNESS_FILE.read_text().splitlines()]
        installs = [row for row in observations if '--target' in row.get('argv', [])]
        assert len(installs) == 4
        assert all(row['witness_uid'] == 0 and row['uid'] == pwd.getpwnam('www-data').pw_uid and row['exit'] == 0 and
                   '--no-deps' in row['argv'] and '--offline' in row['argv'] and '--no-build' in row['argv'] and
                   '--no-build-isolation' in row['argv'] and Path(row['argv'][-1]).suffix == '.whl' and
                   SITE in Path(row['argv'][row['argv'].index('--target') + 1]).resolve().parents for row in installs)
        assert missing.split('==')[0] not in inspect_environment(paths.runtime_venv)
        # Orphans and broken metadata remain scratch only. Restart sentinel in
        # overlay Python would execute if any preload imported it.
        orphan = SITE / '.staging/orphan/site'
        orphan.mkdir(parents=True)
        (orphan / 'incomplete.py').write_text('raise RuntimeError("orphan must not execute")')
        for entry in catalog.values():
            init = SITE / 'packages' / entry['slot'] / 'site' / entry['import_name'].replace('.', '/') / '__init__.py'
            init.write_text('from pathlib import Path\nPath("/tmp/scratch-startup-sentinel").touch()\n' + init.read_text())
        # Catalog-backed missing slot is distinct from an unreferenced orphan.
        missing_slot = {'owner': '1', 'project': 'default', 'name': 'docassemble-missingslot26',
                        'import_name': 'docassemble.MissingSlot26', 'slot': 'f' * 32}
        catalog[missing_slot['name']] = missing_slot
        (SITE / 'active.json').write_text(json.dumps(catalog))
        save('overlay-observations.json', observations)
        # Operator test references prove scratch code is NOT a startup dependency.
        # This config is fixture-only; no product config-publication bypass exists.
        import yaml
        config = yaml.safe_load(paths.config_file.read_text())
        config['preloaded interviews'] = ['docassemble.Scratch26:test.yml', 'docassemble.Broken26:test.yml']
        config['administrative interviews'] = [{'interview': 'docassemble.Scratch26:test.yml'}]
        paths.config_file.write_text(yaml.safe_dump(config))

    elif stage == 'restart':
        assert not Path('/tmp/scratch-startup-sentinel').exists(), 'scratch imported during startup'
        health(request)
        assert request('/api/playground_overlay', {'package': 'docassemble-missingslot26'}, key=key, method='DELETE')[0] == 200
        for name in ('Dependency26', 'Broken26', 'ModuleBroken26'):
            assert request('/interview?i=docassemble.' + name + ':test.yml')[0] == 422
            health(request)
        # Archive and native/backend refusal: byte mutation, no hooks run.
        for extra, content in [('docassemble/__init__.py', b'raise RuntimeError("hook")'),
                               ('docassemble/Scratch26/native.so', b'not native'),
                               ('evil.pth', b'import os; os._exit(99)')]:
            original = archives['Scratch26']
            bad = ROOT / 'bad.zip'
            with zipfile.ZipFile(original) as source, zipfile.ZipFile(bad, 'w') as target:
                for row in source.infolist():
                    target.writestr(row, source.read(row))
                target.writestr('docassemble-Scratch26/' + extra, content)
            assert request('/api/playground_overlay', upload=bad, key=key)[0] == 409
        # Genuine different distribution, same module: no shared-target overwrite.
        candidate = ROOT / 'other_distribution-1.0-py3-none-any.whl'
        with zipfile.ZipFile(candidate, 'w') as wheel:
            wheel.writestr('docassemble/Scratch26/__init__.py', '__version__ = "1"')
            wheel.writestr('other_distribution-1.0.dist-info/METADATA', 'Name: other-distribution\nVersion: 1.0\n')
            wheel.writestr('other_distribution-1.0.dist-info/WHEEL', 'Root-Is-Purelib: true\nTag: py3-none-any\n')
            wheel.writestr('other_distribution-1.0.dist-info/RECORD', '')
        code, payload = request('/api/playground_overlay', upload=candidate, key=key)
        assert code == 409 and json.loads(payload)['code'] == 'playground_module_conflict'
        assert json.loads(payload)['packages'] == ['docassemble-scratch26', 'other-distribution']
        # Same name is a slot upgrade, never a module conflict.
        previous = json.loads((SITE / 'active.json').read_text())['docassemble-scratch26']['slot']
        assert request('/api/playground_overlay', upload=archives['Scratch26'], key=key)[0] == 200
        assert json.loads((SITE / 'active.json').read_text())['docassemble-scratch26']['slot'] != previous
        for backend in ('poetry.core.masonry.api', 'hatchling.build', 'pdm.backend'):
            bad = ROOT / 'backend.zip'
            with zipfile.ZipFile(archives['Scratch26']) as source, zipfile.ZipFile(bad, 'w') as target:
                for row in source.infolist():
                    content = source.read(row)
                    if row.filename.endswith('/pyproject.toml'):
                        content = content.replace(b'setuptools.build_meta', backend.encode())
                    target.writestr(row, content)
            assert request('/api/playground_overlay', upload=bad, key=key)[0] == 409
        # Exercise the same bounded whole-runtime drain in unqualified scratch.
        # Full managed checkpoint capture belongs to the qualified control below.
        with MutationLock(paths.state_dir):
            with exclusive_runtime(paths, ROOT, 'restart-quiescence'):
                pass
            restore_runtime(paths, ROOT, 'restart-restore')
        health(request)
        for name in ('Scratch26', 'Dependency26', 'Broken26', 'ModuleBroken26'):
            assert request('/api/playground_overlay', {'package': 'docassemble-' + name.lower()}, key=key, method='DELETE')[0] == 200
        assert json.loads((SITE / 'active.json').read_text()) == {}
        (SITE / 'active.json').write_text('{corrupt')
        health(request)
        (SITE / 'active.json').write_text('{}')
    else:
        raise ValueError('unknown normal-image Playground stage')
    assert snapshot(engine, prefix, paths, service) == before
    assert verify_environment(paths.runtime_venv, before['inventory'], before['material']).ok
    health(request)
    save(stage + '-overlay-argv.json', [json.loads(line) for line in WITNESS_FILE.read_text().splitlines()])
    save(stage + '-result.json', {'passed': True, 'managed_unchanged': True})


def control_readback(engine, prefix, paths, service, request, key, handoff, proof, *, restart=False, live_reader=None):
    assert sha((ROOT / 'Scratch26.zip').read_bytes()) == handoff.binding['zip_sha256'], 'control ZIP changed'
    assert json.loads((SITE / 'active.json').read_text()) == proof['overlay_catalog'], 'control catalog changed'
    expected = proof['authority']
    assert expected['original_zip_sha256'] == handoff.binding['zip_sha256'], 'control handoff ZIP binding changed'
    if restart and live_reader is not None:
        def outer_checks():
            with timed('live-isolation'):
                assert_qualified_overlay_isolated(paths, proof['overlay_catalog'], expected['published_bundle'])
            with timed('live-surface'):
                assert_qualified_overlay_surface(request)
        with timed('live-readback'):
            return live_reader.readback(engine, prefix, service, request, key, outer_checks=outer_checks)
    _, applied = assert_control_authority(engine, prefix, paths, service, request, key,
                                         expected['applied']['request_id'], expected, restart=restart)
    status = health(request)
    assert status['normal_ready'] is True and status['mode'] == 'normal'
    assert status['runtime_state'] == 'locked' and status['locked_converged'] is True
    assert status['journal_phase'] == 'verified'
    revision_id, attempt_id = applied['revision_id'], applied['attempt_id']
    assert status['desired_revision'] == status['applied_revision'] == status['verified_running_revision'] == revision_id
    publication = status['publication']
    assert publication['desired_revision_id'] == publication['verified_running_revision_id'] == revision_id
    assert publication['attempt_id'] == attempt_id
    if restart:
        # Boot resumption replaces build_status's publication with the durable
        # observation; runtime_kind and receipt binding exist only on this path.
        assert status['runtime_kind'] == 'normal'
        assert status['desired_revision_id'] == status['verified_running_revision_id'] == revision_id
        assert status['attempt_id'] == attempt_id
        assert publication['installation'] == 'verified-running'
        for projection in (status, publication):
            assert projection['reconciliation'] == 'resumed-normal' and projection['local_receipt_bound'] is True
            assert projection['local_applied_revision_id'] == revision_id and projection['local_attempt_id'] == attempt_id
    else:
        assert publication['state'] == 'verified-running' and publication['terminal_outcome'] == 'applied-normal'
        assert publication['failure'] is None
    return applied, status


def control_witness(stage):
    raw = private_read(WITNESS / (stage + '.jsonl'))
    observations = [json.loads(line) for line in raw.splitlines()]
    assert all(isinstance(row, dict) and set(row) == {'pid', 'argv', 'uid', 'executable', 'witness_uid', 'exit'}
               and isinstance(row['argv'], list) and all(isinstance(arg, str) for arg in row['argv'])
               and row['executable'] == '/usr/local/libexec/uv-pinned' and row['witness_uid'] == 0
               and type(row['pid']) is int and row['pid'] > 0 and type(row['uid']) is int
               and type(row['exit']) is int for row in observations), 'invalid root exec witness'
    installs = [row for row in observations if '--target' in row['argv']]
    if stage == 'control':
        assert len(installs) == 1, 'qualified overlay target install observation missing'
        assert installs[0]['uid'] == 33 and installs[0]['exit'] == 0
        argv = installs[0]['argv']
        assert argv[0] == '/usr/local/libexec/uv-pinned' and argv[1:4] == ['--no-config', 'pip', 'install']
        assert all(flag in argv for flag in ('--no-deps', '--offline', '--no-build', '--no-build-isolation'))
        target = Path(argv[argv.index('--target') + 1])
        assert target.name == 'site' and target.parent.parent == SITE / '.staging'
        assert re.fullmatch('[0-9a-f]{32}', target.parent.name)  # Workspace UUID is not the final catalog slot.
        wheel = Path(argv[-1])
        assert wheel.parent == target.parent / 'wheels' and wheel.name.startswith('docassemble_qualified26-') and wheel.suffix == '.whl'
    else:
        assert not installs, 'successor stage unexpectedly installed an overlay'
    return {'exit': 0, 'sha256': sha(raw)}


def execute(stage, binding=None):
    global TIMING, WITNESS_FILE
    if stage == 'fence':
        # Maintenance deliberately has no normal web process to observe.
        main('fence')
        return
    import select as readiness
    from contextlib import ExitStack
    ROOT.mkdir(exist_ok=True)
    try:
        with ControlHandoff(binding, stage) if stage in STAGES else nullcontext() as handoff, ExitStack() as readers:
            live_reader = None
            restart_reader = None
            if handoff is not None:
                assert source_sha256(Path(__file__).parent) == binding['source_sha256'], 'control proof source changed'
                assert re.fullmatch('[0-9a-f]{12,64}', Path('/etc/hostname').read_text().strip())
                assert binding['container_id'].startswith(Path('/etc/hostname').read_text().strip()), 'control container changed'
                for previous_stage, record in handoff.records.items():
                    assert control_witness(previous_stage) == record['witness'], 'predecessor witness changed'
                if stage == 'control-restart':
                    restart_reader = readers.enter_context(ControlRestartReader(handoff, Path(__file__).parent, ExecutorPaths.from_env()))
            with ControlTiming(ROOT / (stage + '-diagnostics')) if stage in ('control', 'control-checkpoint', 'control-restart') else nullcontext() as timing:
                TIMING = timing
                with timed('stage'):
                    WITNESS.mkdir(mode=0o700, exist_ok=True)
                    WITNESS_FILE = WITNESS / (stage + '.jsonl')
                    witness = subprocess.Popen([sys.executable, str(Path(__file__).with_name('playground_exec_witness.py')), str(WITNESS_FILE)], stdout=subprocess.PIPE, text=True)
                    try:
                        if TIMING is not None:
                            TIMING.witness = witness
                        breadcrumb('witness-started')
                        assert readiness.select([witness.stdout], [], [], 10)[0], 'root exec witness did not start'
                        assert witness.stdout.readline().strip() == 'READY', 'root exec witness unavailable'
                        breadcrumb('witness-ready')
                        pending = (main(stage, handoff, restart_reader=restart_reader) if restart_reader is not None else
                                   main(stage, handoff) if handoff is not None else main(stage))
                    except BlockingIOError:
                        blocked(ExecutorPaths.from_env(), ROOT, stage, 'exclusive authority contention')
                        raise
                    finally:
                        breadcrumb('witness-stop')
                        witness.terminate()
                        with timed('witness-wait'):
                            assert witness.wait(timeout=10) == 0, 'root exec witness failed'
                        if WITNESS_FILE.exists():
                            save(stage + '-root-execs.json', [json.loads(line) for line in WITNESS_FILE.read_text().splitlines()])
                    if handoff is not None:
                        proof, result_name, result = pending
                        retained_witness = control_witness(stage)
                        with timed('handoff-commit'):
                            if live_reader is not None:
                                assert sha((ROOT / 'Scratch26.zip').read_bytes()) == handoff.binding['zip_sha256'], 'control ZIP changed'
                                assert json.loads((SITE / 'active.json').read_text()) == proof['overlay_catalog'], 'control catalog changed'
                                live_reader.continuity()
                            if restart_reader is not None:
                                assert sha((ROOT / 'Scratch26.zip').read_bytes()) == handoff.binding['zip_sha256'], 'control ZIP changed'
                                assert_qualified_overlay_isolated(ExecutorPaths.from_env(), proof['overlay_catalog'], proof['authority']['published_bundle'])
                                assert_qualified_overlay_surface(restart_reader.bounded_request)
                                restart_reader.continuity()
                            cleanup_session_credentials()
                            assert_control_audit(proof['authority']['managed_audit_sha256'], restart=stage == 'control-restart')
                            handoff.complete(proof, retained_witness)
                        if result_name:
                            with timed('final-save'):
                                save(result_name, dict(result, stage=stage, control_run_id=binding['run_id'],
                                                       control_container_id=binding['container_id']))
    finally:
        TIMING = None
        cleanup_session_credentials()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--control-run-id')
    parser.add_argument('--control-zip-sha256')
    parser.add_argument('--control-container-id')
    parser.add_argument('--control-source-sha256')
    parser.add_argument('stage')
    args = parser.parse_args(sys.argv[1:])
    control_binding = {'run_id': args.control_run_id, 'zip_sha256': args.control_zip_sha256,
                       'container_id': args.control_container_id, 'source_sha256': args.control_source_sha256}
    execute(args.stage, control_binding if args.stage in STAGES else None)
