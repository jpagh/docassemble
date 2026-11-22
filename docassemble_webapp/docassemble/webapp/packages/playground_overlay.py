"""Disposable, opt-in Playground distributions; never managed environment intent.

Only py3-none-any wheels cross the install boundary. Generated projects use
trusted static setuptools metadata and retained pinned tooling, offline, without
compiler, dependencies or package-supplied backends. Poetry/hatch/PDM/native
sources receive developer refusals. No submitted Python is imported here.

Discovery is late and locked-first. Ordinary missing dependencies/import errors
are local developer failures, not admission events. Arbitrary in-process Python
(os._exit, OOM, infinite imports) is NOT contained: upstream Playground trust.
"""
import ast
import fcntl
import importlib.metadata
import json
import os
import pwd
import re
import shutil
import stat
import subprocess
import sys
import time
import tomllib
import uuid
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from email.parser import BytesParser
from pathlib import Path, PurePosixPath

import tomli_w
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

MAX_ARCHIVE = 100 * 1024 * 1024
MAX_CATALOG = 1024 * 1024
DEADLINE = 120
UV = Path('/usr/local/libexec/uv-pinned')
TOOLING = Path('/usr/share/docassemble/playground-tooling/wheels')
PINS = {'setuptools': '83.0.0', 'wheel': '0.47.0', 'packaging': '26.2'}
RESERVED = {'base', 'demo', 'webapp'}


class OverlayRefusal(Exception):
    def __init__(self, code, message, status=409, **details):
        super().__init__(message)
        self.status = status
        self.payload = {'kind': 'playground-overlay', 'code': code, 'message': message, **details}


def refuse(code, message, status=409, **details):
    raise OverlayRefusal(code, message, status, **details)


def enabled():
    return os.environ.get('DA_PLAYGROUND_OVERLAY_ENABLED') == 'true'


def no_symlinks(path):
    return not any(part.is_symlink() for part in (path, *path.parents))


def overlaps(left, right):
    left, right = left.resolve(), right.resolve()
    return left == right or left in right.parents or right in left.parents


def protected_roots():
    roots = [Path(sys.prefix), Path(sys.base_prefix), Path('/usr/share/docassemble/managed'),
             Path('/usr/share/docassemble/executor-venv'), Path('/usr/share/docassemble/local3.14'),
             Path('/usr/share/docassemble/uv-python'), Path('/var/lib/docassemble/managed'),
             Path('/var/run/docassemble'), Path('/var/log'), Path('/var/cache/docassemble/uv'),
             Path('/var/lib/docassemble/artifacts'), Path('/var/lib/docassemble-build'),
             Path('/opt/docassemble-executor'), Path('/opt/docassemble-fixture'), TOOLING.parent]
    for name in ('DA_MANAGED_STATE_DIR', 'DA_RUN_DIR', 'DA_RECOVERY_RUN_DIR',
                 'DA_MANAGED_ARTIFACT_ROOT', 'DA_EXECUTOR_ARTIFACT_ROOT', 'DA_MANAGED_SECRET_ROOT',
                 'DA_MANAGED_WEB_SECRET_ROOT', 'DA_INDEX_CREDENTIAL_ROOT', 'DA_DURABLE_WORK_STORE',
                 'DA_BUNDLE_DIR', 'UV_CACHE_DIR', 'UV_PYTHON_INSTALL_DIR',
                 'DA_PLAYGROUND_RUNTIME_VENV', 'DA_PLAYGROUND_EXECUTOR_VENV'):
        if os.environ.get(name):
            roots.append(Path(os.environ[name]))
    if os.environ.get('DA_QUALIFIED_IMAGE_BASELINE'):
        roots.append(Path(os.environ['DA_QUALIFIED_IMAGE_BASELINE']).parent)
    config = importlib.import_module('docassemble.webapp.config')
    for name in ('UPLOAD_DIRECTORY', 'PACKAGE_DIRECTORY', 'FULL_PACKAGE_DIRECTORY'):
        value = getattr(config, name, None)
        if value:
            roots.append(Path(value))
    da_root = Path(os.environ.get('DA_ROOT', '/usr/share/docassemble'))
    roots += [da_root / part for part in ('files', 'config', 'backup', 'log')]
    return roots


def configured_root(*, owner_uid=None):
    if not enabled():
        refuse('playground_overlay_disabled', 'Playground overlay is disabled.')
    value = os.environ.get('DA_PLAYGROUND_SITE', '')
    root = Path(value)
    try:
        uid = pwd.getpwnam('www-data').pw_uid if owner_uid is None else owner_uid
        info = root.stat()
        valid = (bool(value) and root.is_absolute() and '..' not in root.parts and
                 root.is_dir() and no_symlinks(root) and info.st_uid == uid and
                 not info.st_mode & 0o022 and os.access(root, os.R_OK | os.W_OK | os.X_OK) and
                 not any(overlaps(root, protected) for protected in protected_roots()))
    except (OSError, KeyError):
        valid = False
    if not valid:
        refuse('playground_overlay_unconfigured',
               'Playground overlay is unconfigured; no package was installed.')
    return root


def import_name(value):
    if not isinstance(value, str) or not re.fullmatch(r'docassemble\.[A-Za-z_][A-Za-z_0-9]*', value):
        refuse('playground_unsupported_payload', 'One docassemble.<identifier> import subtree is required.')
    short = value.split('.')[1]
    if short.lower() in RESERVED or re.fullmatch(r'playground[0-9]+.*', short, re.IGNORECASE):
        refuse('playground_reserved_module', 'Core and legacy Playground import spaces are reserved.')
    return value


def runtime_sites():
    # Explicit locked sites, never process-global metadata (which may see scratch).
    prefix = Path(os.environ.get('DA_PLAYGROUND_RUNTIME_VENV', sys.prefix))
    return sorted(prefix.glob('lib/python*/site-packages'))


def installed_packages(sites):
    found = {}
    for distribution in importlib.metadata.distributions(path=[str(site) for site in sites]):
        name = distribution.metadata['Name']
        source = {'kind': 'registry'}
        direct = distribution.read_text('direct_url.json')
        if direct:
            try:
                data = json.loads(direct)
                # Credentials never belong in a collision response.
                source = {'kind': 'git' if 'vcs_info' in data else 'archive'}
            except (ValueError, TypeError):
                source = {'kind': 'installed'}
        found[canonicalize_name(name)] = {'name': name, 'version': distribution.version, 'source': source}
    return found


def check_collisions(name, module, sites, catalog, owner):
    installed = installed_packages(sites).get(name)
    if installed:
        refuse('playground_name_conflicts_with_installed',
               'Playground package name conflicts with an installed package.', installed=installed,
               resolution={'method': 'DELETE', 'path': '/api/package',
                           'body': {'package': installed['name']},
                           'authority': 'manage_packages API key and current managed removal authority (owner or authorised admin; allow updates policy)',
                           'next_step': 'retry after removal'})
    short = module.split('.')[1]
    for site in sites:
        if (site / 'docassemble' / short).exists() or (site / 'docassemble' / (short + '.py')).exists():
            refuse('playground_module_conflict', 'Import path is already claimed by a locked package.',
                   packages=[name, {'name': module, 'source': 'locked-runtime'}], import_name=module)
    for entry in catalog.values():
        if entry['name'] == name:
            if entry['owner'] != str(owner):
                refuse('playground_owner_conflict', 'Another developer owns this Playground distribution.', package=name)
            continue  # Same normalized distribution is an upgrade, not a module conflict.
        if entry['import_name'] == module:
            refuse('playground_module_conflict', 'Two Playground packages claim the same import path.',
                   packages=[entry['name'], name], import_name=module)


@dataclass(frozen=True)
class Material:
    name: str
    version: str
    import_name: str
    dependencies: tuple


def archive_files(path):
    try:
        with zipfile.ZipFile(path) as archive:
            rows = archive.infolist()
            if len(rows) > 20000 or sum(row.file_size for row in rows) > MAX_ARCHIVE:
                refuse('playground_invalid_archive', 'Expanded archive exceeds 100 MiB.', 400)
            result = {}
            seen = set()
            for row in rows:
                name = PurePosixPath(row.filename)
                if (name.is_absolute() or '\\' in row.filename or '..' in name.parts or
                        row.filename in seen or not name.parts or
                        stat.S_ISLNK(row.external_attr >> 16) or
                        stat.S_IFMT(row.external_attr >> 16) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                    refuse('playground_invalid_archive', 'Unsafe or duplicate archive path.', 400)
                if (any(str(parent) in result for parent in name.parents) or
                        any(name in PurePosixPath(existing).parents for existing in result)):
                    refuse('playground_invalid_archive', 'Archive file/directory path collision.', 400)
                seen.add(row.filename)
                if not row.is_dir():
                    result[row.filename] = archive.read(row)
            return result
    except (OSError, ValueError, zipfile.BadZipFile, RuntimeError):
        refuse('playground_invalid_archive', 'Unreadable package archive.', 400)


def metadata_material(data):
    try:
        metadata = BytesParser().parsebytes(data)
        name, version = metadata['Name'], str(Version(metadata['Version']))
        if not name:
            raise ValueError()
        requirement = Requirement(name)
        if requirement.url or requirement.extras or requirement.specifier or requirement.marker:
            raise ValueError()
        dependencies = tuple(metadata.get_all('Requires-Dist') or [])
        for dependency in dependencies:
            if Requirement(dependency).url:
                raise ValueError()
        return canonicalize_name(name), version, dependencies
    except (ValueError, TypeError):
        refuse('playground_unsupported_payload', 'Static package name, version and registry dependencies are required.')


def payload_module(files):
    modules = set()
    for filename in files:
        parts = PurePosixPath(filename).parts
        if parts[0] != 'docassemble' or len(parts) < 3:
            refuse('playground_unsupported_payload', 'Only one docassemble import subtree and ordinary data are supported.')
        modules.add(import_name('docassemble.' + parts[1]))
        if (any(part in ('__pycache__', 'sitecustomize.py', 'usercustomize.py') for part in parts) or
                Path(filename).suffix.lower() in ('.pth', '.so', '.pyd', '.dll', '.dylib', '.pyc', '.o', '.c', '.cpp', '.h', '.rs')):
            refuse('playground_unsupported_payload', 'Import hooks and native/compiled extensions are unsupported.')
    if len(modules) != 1:
        refuse('playground_unsupported_payload', 'Exactly one import subtree is required.')
    module = next(iter(modules))
    if module.replace('.', '/') + '/__init__.py' not in files:
        refuse('playground_unsupported_payload', 'The package initializer is missing.')
    return module


def validate_wheel(path):
    files = archive_files(path)
    metadata = [name for name in files if name.endswith('.dist-info/METADATA')]
    if len(metadata) != 1:
        refuse('playground_unsupported_payload', 'One wheel distribution is required.')
    if len(PurePosixPath(metadata[0]).parts) != 2:
        refuse('playground_unsupported_payload', 'Wheel metadata must be a top-level distribution directory.')
    prefix = metadata[0].rsplit('/', 1)[0] + '/'
    name, version, dependencies = metadata_material(files[metadata[0]])
    wheel = BytesParser().parsebytes(files.get(prefix + 'WHEEL', b''))
    if wheel.get('Root-Is-Purelib', '').lower() != 'true' or wheel.get_all('Tag') != ['py3-none-any']:
        refuse('playground_unsupported_payload', 'Only pure-Python py3-none-any wheels are supported; native extensions cannot be built.')
    payload = {}
    for filename, data in files.items():
        if filename.startswith(prefix):
            tail = filename[len(prefix):]
            if tail not in ('METADATA', 'WHEEL', 'RECORD', 'top_level.txt', 'LICENSE', 'LICENSE.txt') and not tail.startswith('licenses/'):
                refuse('playground_unsupported_payload', 'Wheel scripts, entry points and install hooks are unsupported.')
        else:
            payload[filename] = data
    module = payload_module(payload)
    return Material(name, version, module, dependencies)


def validate_legacy_build_files(files, prefix, module):
    """Allow only our generated serializer, never uploaded executable build code."""
    if prefix + 'setup.cfg' in files and files[prefix + 'setup.cfg'] != b'[metadata]\nlong_description = file: README.md\n':
        refuse('playground_unsupported_payload', 'Custom setup.cfg commands are unsupported.')
    if prefix + 'setup.py' not in files:
        return
    source = Path(__file__).parents[1] / 'files' / 'savedfile.py'
    generator = next(node for node in ast.parse(source.read_text()).body
                     if isinstance(node, ast.FunctionDef) and node.name == 'make_package_dir')
    assignments = [node for node in generator.body if
                   isinstance(node, (ast.Assign, ast.AugAssign)) and
                   isinstance(node.targets[0] if isinstance(node, ast.Assign) else node.target, ast.Name) and
                   (node.targets[0] if isinstance(node, ast.Assign) else node.target).id == 'setuppy']
    namespace = {'pkgname': import_name(module).split('.')[1], 'info': {'version': '1', 'description': '', 'author_name': '',
                 'author_email': '', 'license': '', 'url': ''}, 'readme': '', 'dependencies': "'example'"}
    # These nodes are trusted application source, not uploaded setup.py.
    exec(compile(ast.Module(body=assignments, type_ignores=[]), str(source), 'exec'), namespace)  # noqa: S102 - application-owned AST only
    def normalized(tree):
        call = tree.body[-1].value
        if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name) or call.func.id != 'setup':
            raise ValueError()
        mutable = {'version', 'description', 'long_description', 'author', 'author_email', 'license', 'url', 'install_requires'}
        for keyword in call.keywords:
            if keyword.arg in mutable:
                value = keyword.value
                if isinstance(value, (ast.List, ast.Tuple)):
                    valid = all(isinstance(item, ast.Constant) and type(item.value) is str for item in value.elts)
                else:
                    valid = isinstance(value, ast.Constant) and type(value.value) in (str, int)
                if not valid:
                    raise ValueError()
                keyword.value = ast.Constant(value='<metadata>')
        return ast.dump(tree, include_attributes=False)
    try:
        if normalized(ast.parse(files[prefix + 'setup.py'].decode())) != normalized(ast.parse(namespace['setuppy'])):
            raise ValueError()
    except (ValueError, SyntaxError, AttributeError, UnicodeError):
        refuse('playground_unsupported_payload', 'Custom setup.py commands are unsupported; only the application-generated serializer is accepted.')


def sanitize_source(path, destination):
    files = archive_files(path)
    projects = [name for name in files if name.endswith('/pyproject.toml')]
    if len(projects) != 1:
        refuse('playground_unsupported_payload', 'A generated-format ZIP with static setuptools metadata is required.')
    prefix = projects[0][:-len('pyproject.toml')]
    try:
        config = tomllib.loads(files[projects[0]].decode())
        build, project = config['build-system'], config['project']
        tool = config.get('tool', {})
        setuptools = tool.get('setuptools', {}) if isinstance(tool, dict) else None
        if not all(isinstance(value, dict) for value in (build, project, setuptools)):
            raise TypeError()
        if (build.get('build-backend') != 'setuptools.build_meta' or 'backend-path' in build or
                project.get('dynamic') or project.get('scripts') or project.get('entry-points') or
                project.get('gui-scripts') or setuptools.get('ext-modules')):
            raise ValueError()
        name, version = project['name'], str(Version(project['version']))
        requirement = Requirement(name)
        if requirement.url or requirement.extras or requirement.specifier or requirement.marker:
            raise ValueError()
        dependencies = project.get('dependencies', [])
        if not isinstance(dependencies, list):
            raise TypeError()
        for declaration in dependencies:
            if Requirement(declaration).url:
                raise ValueError()
    except (KeyError, TypeError, ValueError, UnicodeError):
        refuse('playground_unsupported_payload', 'Only static trusted setuptools projects are supported; poetry/hatch/PDM/custom backends and native builds are refused.')
    payload = {}
    allowed = {'pyproject.toml', 'PKG-INFO', 'setup.py', 'setup.cfg', 'MANIFEST.in', 'README.md', 'LICENSE', '.gitignore'}
    for filename, data in files.items():
        if not filename.startswith(prefix):
            refuse('playground_unsupported_payload', 'Multiple source roots are unsupported.')
        relative = filename[len(prefix):]
        if relative.startswith('docassemble/'):
            payload[relative] = data
        elif relative not in allowed:
            refuse('playground_unsupported_payload', 'Custom build files are unsupported.')
    # Uploaded setup.py/cfg/MANIFEST are never copied or executed. The generated
    # legacy setup.py is only serialization; all build instructions are recreated.
    module = payload_module(payload)
    if canonicalize_name(module) != canonicalize_name(name):
        refuse('playground_unsupported_payload', 'Generated distribution and import identity must match.')
    validate_legacy_build_files(files, prefix, module)
    destination.mkdir()
    for filename, data in payload.items():
        target = destination / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    trusted = {'build-system': {'requires': ['setuptools==83.0.0'], 'build-backend': 'setuptools.build_meta'},
               'project': {'name': name, 'version': version, 'dependencies': dependencies},
               'tool': {'setuptools': {'include-package-data': True,
                                     'packages': {'find': {'where': ['.'], 'include': [module, module + '.*'], 'namespaces': True}},
                                     'package-data': {module: ['**/*']}}}}
    (destination / 'pyproject.toml').write_text(tomli_w.dumps(trusted))
    return Material(canonicalize_name(name), version, module, tuple(dependencies))


class Overlay:
    def __init__(self, *, owner_uid=None, sites=None):
        self.root = configured_root(owner_uid=owner_uid)
        self.owner_uid = owner_uid
        self.sites = runtime_sites() if sites is None else sites

    def validate(self):
        if configured_root(owner_uid=self.owner_uid) != self.root:
            refuse('playground_overlay_unconfigured', 'Playground overlay configuration changed.')
        return self.root

    def path(self, *parts):
        path = self.root.joinpath(*parts)
        if not no_symlinks(path) or self.root not in path.parents:
            refuse('playground_unsafe_path', 'Unsafe scratch path refused.')
        return path

    @contextmanager
    def lock(self):
        self.validate()
        with self.path('overlay.lock').open('a') as handle:
            deadline = time.monotonic() + DEADLINE
            while True:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        refuse('playground_overlay_busy', 'Another scratch installation is still running; retry later.')
                    time.sleep(0.05)
            yield deadline

    def catalog(self):
        path = self.path('active.json')
        try:
            if not path.exists():
                return {}
            if path.stat().st_size > MAX_CATALOG:
                raise ValueError()
            catalog = json.loads(path.read_text())
            if not isinstance(catalog, dict) or len(catalog) > 1000:
                raise ValueError()
            for key, entry in catalog.items():
                if (set(entry) != {'owner', 'project', 'name', 'import_name', 'slot'} or
                        entry['name'] != key or canonicalize_name(key) != key or
                        not re.fullmatch('[0-9a-f]{32}', entry['slot']) or
                        not all(isinstance(value, str) for value in entry.values())):
                    raise ValueError()
                import_name(entry['import_name'])
            return catalog
        except (OSError, ValueError, TypeError, OverlayRefusal):
            refuse('playground_catalog_invalid', 'Playground scratch catalog is corrupt; discovery is disabled. Remove the corrupt catalog or reinstall via an operator.')

    def save_catalog(self, catalog):
        temporary = self.path(uuid.uuid4().hex + '.json')
        try:
            with temporary.open('x') as handle:
                json.dump(catalog, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path('active.json'))
        finally:
            temporary.unlink(missing_ok=True)

    @contextmanager
    def workspace(self):
        self.validate()
        staging = self.path('.staging')
        staging.mkdir(exist_ok=True, mode=0o700)
        path = self.path('.staging', uuid.uuid4().hex)
        path.mkdir(mode=0o700)
        try:
            yield path
        finally:
            # Cleanup failure leaves unreferenced scratch, never environment state.
            try:
                if no_symlinks(path):
                    shutil.rmtree(path)
            except OSError:
                self.diagnostic({'warning': 'Unreferenced staging cleanup failed', 'path': str(path)})

    def diagnostic(self, row):
        try:
            path = self.path('overlay-install.log')
            if path.exists() and path.stat().st_size > 128 * 1024:
                path.write_text('')
            with path.open('a') as handle:
                handle.write(json.dumps(row)[:32768] + '\n')
        except (OSError, OverlayRefusal):
            pass  # Diagnostics are untrusted, optional, never managed proof.

    def command(self, argv, workspace, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            refuse('playground_install_failed', 'Playground install exceeded its 120 second deadline.', 422)
        home = workspace / 'home'
        home.mkdir(exist_ok=True)
        environment = {'PATH': str(Path(sys.prefix) / 'bin'), 'HOME': str(home),
                       'TMPDIR': str(workspace), 'UV_CACHE_DIR': str(workspace / 'cache'),
                       'UV_PYTHON_DOWNLOADS': 'never', 'PYTHONNOUSERSITE': '1',
                       'PYTHONDONTWRITEBYTECODE': '1', 'LANG': 'C.UTF-8'}
        # Retain the existing caller/runtime authority through the guardian; it
        # reaps descendants even if the web process dies. No detached installers.
        from docassemble_executor.authority import RuntimeLock, guarded_popen
        from docassemble_executor.capabilities import Capabilities, current
        state = Path(os.environ['DA_MANAGED_STATE_DIR'])
        caller = current()
        if not caller or not (state / 'runtime.lock').is_file():
            refuse('playground_install_failed', 'The accepted web request/runtime lease is unavailable.', 422)
        with Capabilities(state).accept(caller) as capability:
            if not capability:
                refuse('playground_install_failed', 'The accepted web request lease is unavailable.', 422)
            with RuntimeLock(state, shared=True) as runtime_fd, (workspace / 'command.log').open('w+') as output:
                process = guarded_popen(argv, runtime_fd, extra_fds=capability.fds,
                                        env=environment, cwd=str(workspace), stdout=output,
                                        stderr=subprocess.STDOUT)
                try:
                    process.wait(timeout=remaining)
                except subprocess.TimeoutExpired:
                    process.terminate()  # Guardian cancels and reaps its group.
                    process.wait()
                    refuse('playground_install_failed', 'Playground install exceeded its 120 second deadline.', 422)
                output.seek(0)
                detail = output.read(32768)
        self.diagnostic({'argv': argv, 'uid': os.geteuid(), 'exit': process.returncode, 'output': detail})
        if process.returncode:
            refuse('playground_install_failed', 'Offline pure-Python Playground installation failed.', 422, detail=detail)
        return detail

    def tooling(self):
        found = []
        try:
            if not no_symlinks(TOOLING):
                raise ValueError()
            for name, version in PINS.items():
                wheels = list(TOOLING.glob(name + '-' + version + '-*.whl'))
                if (len(wheels) != 1 or not no_symlinks(wheels[0]) or
                        wheels[0].stat().st_uid != 0 or wheels[0].stat().st_mode & 0o022):
                    raise ValueError()
                files = archive_files(wheels[0])
                metadata = next(data for filename, data in files.items() if filename.endswith('.dist-info/METADATA'))
                identity, actual, _ = metadata_material(metadata)
                if identity != name or actual != version:
                    raise ValueError()
                found.append(str(wheels[0]))
        except (OSError, ValueError, StopIteration, OverlayRefusal):
            refuse('playground_tooling_unavailable', 'Retained pinned offline Playground build tooling is unavailable.')
        return found

    def install(self, source, owner, project='default'):
        with self.lock() as deadline, self.workspace() as workspace:
            private = workspace / source.name
            shutil.copyfile(source, private)
            catalog = self.catalog()
            if private.suffix == '.whl':
                material = validate_wheel(private)
            elif private.suffix == '.zip':
                material = sanitize_source(private, workspace / 'project')
            else:
                refuse('playground_unsupported_payload', 'Upload a generated-format ZIP or py3-none-any wheel.', 400)
            check_collisions(material.name, material.import_name, self.sites, catalog, owner)
            try:
                if UV.stat().st_uid != 0 or UV.stat().st_mode & 0o022 or not no_symlinks(UV):
                    refuse('playground_tooling_unavailable', 'Pinned uv is unavailable.')
                if self.command([str(UV), '--version'], workspace, deadline).split()[:2] != ['uv', '0.12.21']:
                    refuse('playground_tooling_unavailable', 'Playground requires pinned uv 0.12.21.')
                if private.suffix == '.zip':
                    tooling = self.tooling()
                    build = workspace / 'build-venv'
                    self.command([str(UV), '--no-config', 'venv', '--offline', '--python', str(Path(sys.executable).resolve()), str(build)], workspace, deadline)
                    self.command([str(UV), '--no-config', 'pip', 'install', '--python', str(build / 'bin/python'),
                                  '--no-deps', '--no-build', '--no-build-isolation', '--offline', *tooling], workspace, deadline)
                    self.command([str(UV), '--no-config', 'build', '--wheel', '--offline', '--no-build-isolation',
                                  '--python', str(build / 'bin/python'), '--out-dir', str(workspace / 'wheels'),
                                  str(workspace / 'project')], workspace, deadline)
                    wheels = list((workspace / 'wheels').glob('*.whl'))
                    if len(wheels) != 1 or validate_wheel(wheels[0]) != material:
                        refuse('playground_install_failed', 'Generated wheel metadata does not match the source.', 422)
                    private = wheels[0]
                target = workspace / 'site'
                self.command([str(UV), '--no-config', 'pip', 'install', '--python', str(Path(sys.prefix) / 'bin/python'),
                              '--no-deps', '--no-build', '--no-build-isolation', '--offline',
                              '--target', str(target), str(private)], workspace, deadline)
                # Pinned uv creates a target control lock, not distribution data.
                # The guarded command has exited; uploaded root files still fail
                # wheel validation before this exact tool-owned file is removed.
                (target / '.lock').unlink(missing_ok=True)
                self.validate_site(target, material)
            except OSError:
                refuse('playground_install_failed', 'Playground build/install tooling is unavailable.', 422)
            slot = uuid.uuid4().hex
            self.path('packages').mkdir(exist_ok=True, mode=0o700)
            slot_path = self.path('packages', slot)
            slot_path.mkdir(mode=0o700)
            os.replace(target, slot_path / 'site')
            prior = catalog.get(material.name)
            catalog[material.name] = {'owner': str(owner), 'project': project, 'name': material.name,
                                      'import_name': material.import_name, 'slot': slot}
            self.save_catalog(catalog)
            if prior:
                self.delete_slot(prior['slot'])
            return {'kind': 'playground-overlay', 'package': material.name, 'version': material.version,
                    'status': 'installed', 'warnings': ['Scratch only. Dependencies are ignored; install them independently through Package Management.'],
                    'operator_restart_required': self.loaded(material.import_name)}

    def validate_site(self, site, material=None):
        if not no_symlinks(site) or not site.is_dir():
            refuse('playground_install_failed', 'Incomplete Playground installation.', 422)
        files = {}
        for path in site.rglob('*'):
            if path.is_symlink() or not path.is_dir() and not path.is_file():
                refuse('playground_install_failed', 'Unsafe installed payload.', 422)
            if path.is_file():
                files[path.relative_to(site).as_posix()] = path
        metadata = [path for name, path in files.items() if name.endswith('.dist-info/METADATA')]
        if len(metadata) != 1:
            refuse('playground_install_failed', 'Incomplete installed metadata.', 422)
        name, version, dependencies = metadata_material(metadata[0].read_bytes())
        info_prefix = metadata[0].parent.name + '/'
        allowed = {'METADATA', 'WHEEL', 'RECORD', 'top_level.txt', 'LICENSE', 'LICENSE.txt', 'INSTALLER', 'REQUESTED', 'direct_url.json', 'uv_cache.json'}
        for filename in files:
            if filename.startswith(info_prefix):
                tail = filename[len(info_prefix):]
                if tail not in allowed and not tail.startswith('licenses/'):
                    refuse('playground_install_failed', 'Installed hooks or scripts are unsupported.', 422)
        payload = {name: path for name, path in files.items() if not name.startswith(info_prefix)}
        actual = Material(name, version, payload_module(payload), dependencies)
        if material is not None and actual != material:
            refuse('playground_install_failed', 'Installed metadata differs from the validated wheel.', 422)
        return actual

    @staticmethod
    def loaded(module):
        return any(name == module or name.startswith(module + '.') for name in sys.modules)

    def delete_slot(self, slot):
        try:
            path = self.path('packages', slot)
            if path.exists():
                shutil.rmtree(path)
        except (OSError, OverlayRefusal):
            self.diagnostic({'warning': 'Unreferenced slot cleanup failed', 'slot': slot})

    def remove(self, name, owner, admin=False):
        if not isinstance(name, str) or not name:
            refuse('playground_invalid_request', 'A package identifier is required.', 400)
        name = canonicalize_name(name)
        with self.lock():
            catalog = self.catalog()
            entry = catalog.get(name)
            if entry and entry['owner'] != str(owner) and not admin:
                refuse('playground_forbidden', 'Only the owner or an administrator can remove this overlay package.', 403)
            if entry:
                del catalog[name]
                self.save_catalog(catalog)
                self.delete_slot(entry['slot'])
            return {'kind': 'playground-overlay', 'package': name, 'status': 'removed', 'warnings': [],
                    'operator_restart_required': bool(entry and self.loaded(entry['import_name'])),
                    'import_effect': 'New imports revoked; existing sys.modules references keep working until restart. Only restart guarantees full unload.'}
