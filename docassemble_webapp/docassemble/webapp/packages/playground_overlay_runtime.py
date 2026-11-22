"""Late normal-web discovery only; no startup import, pth processing or reload.

Scratch paths follow ALL locked paths. Catalog errors never affect admission,
core probes, managed inventory, checkpoint/restore or environment verification.
"""
import importlib
import importlib.abc
import importlib.machinery
import sys
import threading
import traceback
from pathlib import Path

from flask import (
    abort,
    g,
    has_request_context,
    jsonify,
    render_template_string,
    request,
)
from flask_login import current_user

from .playground_overlay import Overlay, OverlayRefusal, check_collisions

_lock = threading.RLock()
_paths: list[str] = []
_portions: list[str] = []
_origins: set[str] = set()
_active: dict[str, dict] = {}


def authorized(entry):
    return bool(current_user.is_authenticated and current_user.active and
                not current_user.social_id.startswith('disabled$') and
                (current_user.has_role('admin') or current_user.has_role('developer')) and
                (current_user.has_role('admin') or str(current_user.id) == entry['owner']))


def refresh():
    """Read/validate only, without importing any overlay module or repairing it."""
    global _paths, _portions, _active
    with _lock:
        entries, paths = {}, []
        try:
            overlay = Overlay()
            catalog = overlay.catalog()
            for name, entry in catalog.items():
                try:
                    site = overlay.path('packages', entry['slot'], 'site')
                    material = overlay.validate_site(site)
                    if material.name != name or material.import_name != entry['import_name']:
                        continue
                    check_collisions(name, entry['import_name'], overlay.sites, {}, entry['owner'])
                    if any(other['import_name'] == entry['import_name'] for other in entries.values()):
                        continue
                    entries[name] = dict(entry, site=str(site))
                    paths.append(str(site))
                except (OverlayRefusal, OSError):
                    continue  # Suppress a later managed collision; never block publication.
        except (OverlayRefusal, OSError):
            pass
        for path in _paths:
            while path in sys.path:
                sys.path.remove(path)
        sys.path.extend(paths)  # Always AFTER locked paths; no addsitedir/.pth execution.
        namespace = sys.modules.get('docassemble')
        if namespace is not None and isinstance(getattr(namespace, '__path__', None), list):
            for portion in _portions:
                while portion in namespace.__path__:
                    namespace.__path__.remove(portion)
            _portions = [str(Path(path) / 'docassemble') for path in paths]
            namespace.__path__.extend(_portions)  # Legacy namespace, no initializer executed.
        _paths = paths
        _origins.update(paths)
        _active = entries
        importlib.invalidate_caches()
        return entries


def authorize_reference(reference):
    if not isinstance(reference, str):
        return
    module = reference.split(':', 1)[0]
    entries = getattr(g, 'playground_entries', {}) if has_request_context() else {}
    entry = next((entry for entry in entries.values() if module == entry['import_name']), None)
    if entry is not None:
        if not authorized(entry):
            abort(403)
        g.playground_entry = entry
        return
    # Removed/collision-suppressed cached imports must not become public code.
    cached = sys.modules.get(module)
    origin = getattr(cached, '__file__', None)
    if origin and any(Path(path) in Path(origin).resolve().parents for path in _origins):
        abort(404)  # Previously exposed scratch stays classified after disable/reconfiguration.


class ScratchImportGuard(importlib.abc.MetaPathFinder):
    """Ahead of PathFinder: both sys.path and namespace __path__ scratch routes.

    Context-free startup/worker/cron/executor imports are default-deny, with NO
    system exception. These processes are not given overlay settings/paths.
    Already-cached sys.modules references bypass finders until operator restart.
    Direct SourceFileLoader/spec_from_file_location/exec are in-process trust,
    NOT guarded surfaces; the overlay is not a sandbox for arbitrary Python.
    """
    def find_spec(self, fullname, path=None, target=None):
        for entry in _active.values():
            module = entry['import_name']
            if fullname == module or fullname.startswith(module + '.'):
                if not has_request_context():
                    raise ImportError('Playground scratch import requires its owner or an administrator request')
                if not authorized(entry):
                    abort(403)
                g.playground_entry = entry
                return
        if fullname.startswith('docassemble.'):
            spec = importlib.machinery.PathFinder.find_spec(fullname, path)
            locations = ([spec.origin] if spec and spec.origin else []) + list(
                spec.submodule_search_locations or [] if spec else [])
            if any(Path(site) == Path(location) or Path(site) in Path(location).resolve().parents
                   for site in _origins for location in locations):
                raise ImportError('Removed or disabled Playground scratch imports require reinstall and authorised dispatch')
        return


def attach(app):
    """Called after initialize(app), never from setup or synthetic preloads."""
    from docassemble.base.managed import managed_installation
    from docassemble.webapp.recovery import RECOVERY_MODE
    if not managed_installation() or RECOVERY_MODE:
        return

    if not any(isinstance(finder, ScratchImportGuard) for finder in sys.meta_path):
        sys.meta_path.insert(0, ScratchImportGuard())

    @app.before_request
    def overlay_request():
        g.playground_entries = refresh()
        if request.path.startswith('/packagestatic/'):
            authorize_reference((request.view_args or {}).get('package'))
        elif request.endpoint and request.endpoint.startswith('interview.'):
            authorize_reference(request.args.get('i'))


def load_error(error):
    """Classify an authorized scratch request/origin, not every ImportError."""
    if not has_request_context():
        return None
    if isinstance(error, OverlayRefusal):
        return jsonify(error.payload), error.status
    entry = getattr(g, 'playground_entry', None)
    if entry is None:
        for frame in traceback.extract_tb(error.__traceback__):
            origin = Path(frame.filename).resolve()
            match = next((row for row in getattr(g, 'playground_entries', {}).values()
                          if Path(row['site']) in origin.parents), None)
            if match and authorized(match):
                entry = match
                break
    if not entry or not authorized(entry):
        return None
    if getattr(error, 'code', None) in (401, 403):
        return None
    from docassemble.base.save_status import SS_IGNORE, SS_NEW
    from docassemble.base.thread_context import this_thread
    from docassemble.webapp.lock import release_lock
    if getattr(this_thread, 'misc', {}).get('save_status', SS_NEW) != SS_IGNORE:
        try:
            release_lock(this_thread.current_info['session'], this_thread.current_info['yaml_filename'])
        except Exception:  # noqa: BLE001, S110 - preserve the original local error if no interview lock exists
            pass
    detail = ''.join(traceback.format_exception(type(error), error, error.__traceback__))[-16384:]
    # Escaped developer detail, no notification/error-action hook/managed latch.
    return render_template_string('''<!doctype html><title>Playground load failed</title>
<h1>Playground package could not be loaded</h1>
<p>Scratch packages are not production dependencies. Install dependencies independently through Package Management.</p>
<pre>{{ detail }}</pre><a href="/playgroundpackages">Playground packages</a>''', detail=detail), 422
