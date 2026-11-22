"""Managed package-only Playground blueprint, deliberately separate from develop.

Never imports legacy develop views/API/helpers, copies runtime modules, publishes
candidates, or restarts services. Source storage is read-only; all generation and
ML replay writes are confined to private overlay staging.
"""
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import yaml
from docassemble.webapp.extensions import csrf
from docassemble.webapp.packages.playground_overlay import (
    MAX_ARCHIVE,
    Overlay,
    OverlayRefusal,
    import_name,
    no_symlinks,
    refuse,
)
from flask import Blueprint, current_app, jsonify, render_template, request, send_file
from flask_login import current_user
from flask_wtf import FlaskForm
from werkzeug.exceptions import RequestEntityTooLarge

playground_overlay_bp = Blueprint('playground_overlay', __name__,
                                  template_folder='templates')
SECTIONS = {'interview_files': 'playground', 'template_files': 'playgroundtemplate',
            'module_files': 'playgroundmodules', 'static_files': 'playgroundstatic',
            'sources_files': 'playgroundsources'}


@playground_overlay_bp.before_app_request
def before_overlay_upload():
    # Registered before CSRFProtect in managed init_app: refuse configuration
    # before ANY multipart parsing. Do not change Package Management parsing.
    if request.endpoint and request.endpoint.startswith('playground_overlay.') and request.method == 'POST':
        request.max_content_length = min(MAX_ARCHIVE, current_app.config.get('MAX_CONTENT_LENGTH') or MAX_ARCHIVE)
        try:
            Overlay()
            if request.content_length and request.content_length > request.max_content_length:
                raise RequestEntityTooLarge()
        except OverlayRefusal as error:
            return jsonify(error.payload), error.status


@playground_overlay_bp.app_errorhandler(RequestEntityTooLarge)
def upload_too_large(error):
    if request.endpoint and request.endpoint.startswith('playground_overlay.'):
        return jsonify({'kind': 'playground-overlay', 'code': 'playground_invalid_archive',
                        'message': 'Upload exceeds the Playground package size limit.'}), 413
    return error  # Preserve unrelated/managed framework responses.



def authority(write=False, api=False):
    if api:
        from docassemble.webapp.api.helpers import api_verify, get_api_info, get_api_key
        permissions = ['manage_packages'] if write else ['read_packages', 'manage_packages']
        if not api_verify(roles=['admin', 'developer'], permissions=permissions):
            refuse('playground_forbidden', 'Playground authority is required.', 403)
        info = get_api_info(current_user.id, api_key=get_api_key())
        if not info or not set(info.get('permissions', [])).intersection(permissions):
            refuse('playground_forbidden', 'The API key requires package permissions.', 403)
    if (not current_user.is_authenticated or not current_user.active or
            current_user.social_id.startswith('disabled$') or not (current_user.has_role('admin') or current_user.has_role('developer'))):
        refuse('playground_forbidden', 'An active administrator or developer is required.', 403)
    from docassemble.webapp.config import daconfig
    if not daconfig.get('enable playground', True) or (write and (
            not daconfig.get('allow updates', True) or
            not (current_user.has_role('admin') or daconfig.get('developer can install', True)))):
        refuse('playground_forbidden', 'The operator Playground installation policy refuses this request.', 403)
    return str(current_user.id)


def fields(allowed, *, api=False):
    data = request.get_json(silent=True) if request.is_json else request.form.to_dict()
    if data is None:
        data = {}
    if not isinstance(data, dict):
        refuse('playground_invalid_request', 'An object is required.', 400)
    ignored = {'key'} if api else {'csrf_token'}
    query_allowed = {'key'} if api else allowed
    if (set(data) - allowed - ignored or set(request.args) - query_allowed or
            any(len(request.args.getlist(key)) != 1 for key in request.args) or
            set(request.files) - {'uploadfile'} or
            any(len(request.form.getlist(key)) != 1 for key in request.form) or
            any(len(request.files.getlist(key)) != 1 for key in request.files)):
        refuse('playground_unsupported_operation', 'Unsupported Playground operation or fields; managed publication, Git, PyPI and restart are separate operations.')
    return {key: value for key, value in data.items() if key not in ignored}


def project_value(data):
    project = data.get('project', request.args.get('project', 'default'))
    if not isinstance(project, str) or not re.fullmatch('[A-Za-z][A-Za-z0-9]*', project):
        refuse('playground_invalid_request', 'Invalid project identifier.', 400)
    return project


def package_value(value):
    if not isinstance(value, str):
        refuse('playground_invalid_request', 'A package identifier is required.', 400)
    short = re.sub(r'^docassemble[.-]', '', value)
    return import_name('docassemble.' + short).split('.')[1]


def source_area(owner, section):
    from docassemble.webapp.files.savedfile import SavedFile
    area = SavedFile(int(owner), fix=False, section=section)
    return Path(area.directory)


def read_source(owner, section, project, filename):
    """Local reads or authorized cloud downloads, never SavedFile.fix/repair."""
    directory = source_area(owner, section)
    if project != 'default':
        directory /= project
    path = directory / filename
    if not no_symlinks(path) or directory not in path.parents or Path(filename).name != filename:
        refuse('playground_source_unavailable', 'Unsafe Playground source file.', 422)
    from docassemble.webapp.files.savedfile import cloud
    if cloud is not None:
        prefix = section + '/' + str(owner) + '/'
        key_name = prefix + (project + '/' if project != 'default' else '') + filename
        key = cloud.get_key(key_name)
        if key and key.does_exist and key.size <= MAX_ARCHIVE:
            # Read only this authenticated owner's exact key. No source-cache write.
            content = key.get_contents_as_string()
            if isinstance(content, str):
                content = content.encode()
            if len(content) <= MAX_ARCHIVE:
                return content, key.get_epoch_modtime()
    if path.is_file():
        try:
            if path.stat().st_size > MAX_ARCHIVE:
                raise ValueError()
            return path.read_bytes(), path.stat().st_mtime
        except (OSError, ValueError):
            refuse('playground_source_unavailable', 'Playground source is unreadable.', 422)
    refuse('playground_source_unavailable', 'Playground source area or file is missing; no package was installed.', 422)


@contextmanager
def generated_source(overlay, owner, package, project):
    from docassemble.webapp.files.savedfile import make_package_zip
    from docassemble.webapp.ml.hooks import write_ml_source
    package = package_value(package)
    raw, stamp = read_source(owner, 'playgroundpackages', project, 'docassemble.' + package)
    try:
        info = yaml.safe_load(raw)
        if not isinstance(info, dict):
            raise TypeError()
    except (TypeError, ValueError, yaml.YAMLError):
        refuse('playground_source_unavailable', 'Playground package definition is invalid.', 422)
    with overlay.workspace() as workspace:
        areas = {}
        total = len(raw)
        for field, section in SECTIONS.items():
            filenames = info.setdefault(field, [])
            if not isinstance(filenames, list):
                refuse('playground_source_unavailable', 'Package file selections must be lists.', 422)
            directory = workspace / section
            directory.mkdir()
            areas[section] = SimpleNamespace(directory=str(directory))
            for filename in filenames:
                if not isinstance(filename, str) or Path(filename).name != filename or filename in ('.', '..'):
                    refuse('playground_source_unavailable', 'Unsafe source filename.', 422)
                content, mtime = read_source(owner, section, project, filename)
                total += len(content)
                if total > MAX_ARCHIVE:
                    refuse('playground_invalid_archive', 'Package sources exceed 100 MiB.', 400)
                target = directory / filename
                target.write_bytes(content)
                os.utime(target, (mtime, mtime))
                if section == 'playgroundsources' and re.fullmatch(r'ml-.*\.json', filename):
                    def write_json(output, *, filename, project, directory=directory):
                        (directory / filename).write_text(json.dumps(output, sort_keys=True, indent=2))
                    scratch = SimpleNamespace(fix=lambda: None, write_as_json=write_json, finalize=lambda: None)
                    try:
                        try:
                            seed = json.loads(content)
                        except (ValueError, UnicodeError):
                            seed = []  # Invalid seed: refuse only if DB is not authoritative.
                        authority_used = []
                        write_ml_source(scratch, int(owner), project, filename, False,
                                        source_directory=str(directory), training_source=seed,
                                        authority_used=authority_used)
                        overlay.diagnostic({'ml_authority': authority_used[0], 'owner': owner,
                                            'project': project, 'filename': filename})
                    except (ValueError, TypeError):
                        refuse('playground_ml_state_ambiguous', 'Training source is missing or invalid; no package was installed.', 422)
        info['modtime'] = stamp
        info.setdefault('dependencies', [])
        info.setdefault('license', '')
        info.setdefault('url', '')
        info.setdefault('description', 'Playground scratch package')
        author = {'id': int(owner), 'author name': current_user.first_name or 'Developer',
                  'author email': current_user.email, 'author name and email': current_user.email}
        try:
            with make_package_zip(package, info, author, current_user.timezone or 'UTC',
                                  strict=True, scratch_directory=str(workspace), source_areas=areas) as artifact:
                yield Path(artifact.name)
        except (ValueError, OSError, KeyError):
            refuse('playground_source_unavailable', 'Playground source generation failed; check metadata and file selections.', 422)


def uploaded(overlay, upload):
    suffix = Path(upload.filename or '').suffix
    if suffix not in ('.zip', '.whl'):
        refuse('playground_unsupported_payload', 'Upload a generated-format ZIP or py3-none-any wheel.', 400)
    return suffix


@contextmanager
def upload_source(overlay, upload):
    suffix = uploaded(overlay, upload)
    with overlay.workspace() as workspace:
        path = workspace / ('upload' + suffix)
        # Preserve a wheel filename for uv's wheel parser, but never a client path.
        if suffix == '.whl':
            filename = upload.filename
            if Path(filename).name != filename or not re.fullmatch(r'[A-Za-z0-9_.+-]+\.whl', filename):
                refuse('playground_invalid_request', 'Invalid wheel filename.', 400)
            path = workspace / filename
        with path.open('wb') as handle:
            size = 0
            while chunk := upload.stream.read(1024 * 1024):
                size += len(chunk)
                if size > min(MAX_ARCHIVE, current_app.config.get('MAX_CONTENT_LENGTH') or MAX_ARCHIVE):
                    refuse('playground_invalid_archive', 'Upload exceeds the package size limit.', 400)
                handle.write(chunk)
        yield path


def install(overlay, owner, data):
    upload = request.files.get('uploadfile')
    if bool(upload) == bool(data.get('package')):
        refuse('playground_invalid_request', 'Supply exactly one uploadfile or package definition.', 400)
    project = project_value(data)
    source = upload_source(overlay, upload) if upload else generated_source(overlay, owner, data['package'], project)
    try:
        with source as path:
            return overlay.install(path, owner, project)
    except (OSError, ValueError, KeyError, TypeError):
        refuse('playground_install_failed', 'Playground package generation/installation failed; check source metadata and files.', 422)


def entries(overlay, owner):
    return [row for row in overlay.catalog().values()
            if row['owner'] == owner or current_user.has_role('admin')]


def definitions(owner, project):
    directory = source_area(owner, 'playgroundpackages')
    if project != 'default':
        directory /= project
    if not no_symlinks(directory) or not directory.is_dir():
        return []
    return sorted(path.name[len('docassemble.'):] for path in directory.glob('docassemble.*')
                  if path.is_file() and no_symlinks(path))


def browser_response(error=None, result=None, confirmation=None):
    project = project_value({})
    owner = str(current_user.id)
    try:
        overlay = Overlay()
        installed = entries(overlay, owner)
    except OverlayRefusal as failure:
        installed = []
        error = error or failure
    return render_template('develop/playground_overlay.html', form=FlaskForm(),
                           error=error.payload if error else None, result=result,
                           definitions=definitions(owner, project), installed=installed,
                           project=project, confirmation=confirmation), error.status if error else 200


@playground_overlay_bp.route('/api/playground_overlay', methods=['GET', 'POST', 'DELETE'])
@csrf.exempt
def api_overlay():
    try:
        owner = authority(request.method != 'GET', api=True)
        data = fields({'package', 'project'}, api=True)
        overlay = Overlay()
        if request.method == 'GET':
            if data or request.files:
                refuse('playground_invalid_request', 'GET lists authorized scratch installations only.', 400)
            return jsonify({'kind': 'playground-overlay', 'packages': entries(overlay, owner)})
        if request.method == 'POST':
            return jsonify(install(overlay, owner, data))
        if request.files or set(data) - {'package', 'project'} or not data.get('package'):
            refuse('playground_invalid_request', 'DELETE requires a package identifier.', 400)
        return jsonify(overlay.remove(data['package'], owner, current_user.has_role('admin')))
    except OverlayRefusal as error:
        return jsonify(error.payload), error.status


@playground_overlay_bp.route('/playgroundpackages', methods=['GET', 'POST'])
def packages():
    try:
        owner = authority(request.method == 'POST')
        data = fields({'action', 'package', 'project'})
        overlay = Overlay()
        result = None
        if request.method == 'POST':
            if not FlaskForm().validate_on_submit():
                refuse('playground_csrf_rejected', 'CSRF confirmation is required.', 400)
            action = data.pop('action', None)
            if action in ('upload', 'install'):
                if action == 'upload' and not request.files or action == 'install' and request.files:
                    refuse('playground_invalid_request', 'Select the matching source action.', 400)
                result = install(overlay, owner, data)
            elif action == 'remove' and not request.files and data.get('package'):
                result = overlay.remove(data['package'], owner, current_user.has_role('admin'))
            else:
                refuse('playground_invalid_request', 'Select upload, install or remove.', 400)
        return browser_response(result=result)
    except OverlayRefusal as error:
        if not current_user.is_authenticated or error.status == 403:
            return jsonify(error.payload), error.status
        return browser_response(error=error)


@playground_overlay_bp.route('/createplaygroundpackage', methods=['GET', 'POST'])
def create_package():
    try:
        owner = authority(request.method == 'POST' or request.args.get('install') == '1')
        data = fields({'package', 'project', 'install'})
        overlay = Overlay()
        package = data.get('package', request.args.get('package'))
        package_value(package)
        if request.method == 'POST':
            if not FlaskForm().validate_on_submit():
                refuse('playground_csrf_rejected', 'CSRF confirmation is required.', 400)
            data = {'package': package, 'project': project_value(data)}
            return browser_response(result=install(overlay, owner, data))
        if request.args.get('install') == '1':
            return browser_response(confirmation=package)
        with generated_source(overlay, owner, package, project_value(data)) as path:
            # Bytes are consumed before scratch cleanup; no SavedFile upload record.
            from io import BytesIO
            return send_file(BytesIO(path.read_bytes()), mimetype='application/zip',
                             as_attachment=True, download_name='docassemble-' + package + '.zip')
    except OverlayRefusal as error:
        if not current_user.is_authenticated or error.status == 403:
            return jsonify(error.payload), error.status
        return browser_response(error=error)
