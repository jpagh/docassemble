"""Single-use root proof expectations; never product installation authority."""
import fcntl
import hashlib
import json
import os
import re
import stat
import uuid
from pathlib import Path

BASE = Path('/tmp/playground-control-proof')
MAX_BYTES = 2 * 1024 * 1024
MAX_MATERIAL_BYTES = 8 * 1024 * 1024
MAX_CREDENTIAL_INPUT_BYTES = MAX_BYTES + MAX_MATERIAL_BYTES
MAX_MATERIAL_DIAGNOSTIC_BYTES = 4096
STAGES = {
    'control': ('control.started', None, 'installed.json'),
    'control-checkpoint': ('checkpoint.started', 'installed.json', 'checkpoint-complete.json'),
    'control-restart': ('restart.started', 'checkpoint-complete.json', 'resumption-complete.json'),
}
BINDING_FIELDS = {'run_id', 'container_id', 'source_sha256', 'zip_sha256'}
RECORD_FIELDS = {'format', 'stage', 'binding', 'predecessor_sha256', 'started_sha256', 'proof', 'witness'}
AUTHORITY_FIELDS = {'applied', 'original_zip_sha256', 'request_sha256', 'candidate_sha256', 'revision_sha256',
                    'attempt_sha256', 'publication', 'published_bundle', 'claim', 'receipt', 'journal_operation',
                    'journal_receipt_sha256', 'journal_schema_sha256', 'local_applied', 'attempt_ids', 'ownership', 'environment',
                    'environment_full_snapshot_sha256', 'environment_snapshot_sha256', 'hosts', 'managed_audit_sha256'}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _canonical_size(value, limit):
    # Count before allocating the complete transport buffer; identical encoding
    # to canonical(), with no permission to borrow another component's capacity.
    size = 0
    for chunk in json.JSONEncoder(sort_keys=True, separators=(',', ':'), allow_nan=False).iterencode(value):
        size += len(chunk.encode())
        assert size <= limit, 'canonical input exceeds bound'
    return size


def validate_material(material, observation=None):
    assert type(material) is dict, 'invalid material map'
    for filename, hashes in material.items():
        assert type(filename) is str and filename and '\x00' not in filename
        path = Path(filename)
        assert path.parts and not path.is_absolute() and '..' not in path.parts, 'unsafe material path'
        assert type(hashes) is str or (type(hashes) is list and hashes), 'invalid material hashes'
        for value in hashes if type(hashes) is list else (hashes,):
            assert type(value) is str and re.fullmatch('[0-9a-f]{64}', value), 'invalid material hash'
    size = _canonical_size(material, MAX_MATERIAL_BYTES)
    if observation is not None:
        observation.sizes['canonical_material'] = size
        observation.sizes['entries'] = len(material)
    return material


def material_json(raw, observation=None):
    """Full retained wheel map; product formatting, never duplicate/nonfinite fields."""
    if observation is not None: observation.subcheck = 'material-json'
    assert type(raw) is bytes and len(raw) <= MAX_MATERIAL_BYTES, 'material input exceeds bound'
    def pairs(items):
        result = {}
        for key, value in items:
            assert key not in result, 'duplicate material field'
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=pairs,
                       parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite material')))
    return validate_material(value, observation)


def credential_envelope_size(payload, observation=None):
    if observation is not None: observation.subcheck = 'envelope-size'
    assert type(payload) is dict
    residual = dict(payload)
    if 'runtime_material' in residual: residual['runtime_material'] = None
    size = _canonical_size(residual, MAX_BYTES)
    if observation is not None: observation.sizes['envelope'] = size
    return size


def credential_input(payload, observation=None):
    envelope_size = credential_envelope_size(payload, observation)
    if observation is not None: observation.subcheck = 'material-json'
    material = payload.get('runtime_material')
    if material is not None:
        validate_material(material, observation)
    if observation is not None: observation.subcheck = 'transport-size'
    material_size = 4 if material is None else _canonical_size(material, MAX_MATERIAL_BYTES)
    size = envelope_size - 4 + material_size
    if observation is not None: observation.sizes['transport'] = size
    assert size <= MAX_CREDENTIAL_INPUT_BYTES, 'credential input exceeds bound'
    raw = canonical(payload)
    assert len(raw) == size
    return raw


class MaterialObservation:
    """Fixed nonsecret slots from the authentication descriptors, not a restat log."""
    ROLES = ('parent', 'bundle', 'manifest', 'inventory', 'material')
    SUBCHECKS = ('file-metadata', 'file-size', 'manifest-identity', 'selected-sha256',
                 'snapshot-stability', 'path-binding', 'material-json', 'runtime-material', 'envelope-size', 'transport-size')
    COMPARISONS = ('snapshot', 'manifest_snapshot', 'selected_snapshot', 'bundle_snapshot', 'parent_snapshot', 'path_binding')

    def __init__(self, action, role):
        assert type(action) is str and action in ('provision', 'revoke', 'live')
        assert type(role) is str and role in ('runner', 'live')
        self.action, self.role = action, role
        self.subcheck = 'file-metadata'
        self.worker_uid = self.worker_gid = None
        self.reset_retained_reads()

    def reset_retained_reads(self):
        # Live verification can reuse this object across bundles/read calls.
        self.metadata = {name: {'before': None, 'after': None} for name in self.ROLES}
        self.comparisons = {name: None for name in self.COMPARISONS}
        self.sizes = {name: None for name in ('bytes_read', 'canonical_material', 'envelope', 'transport', 'entries')}

    def begin_file_read(self, role):
        assert role in ('manifest', 'inventory', 'material')
        # Even open/initial-size refusal must describe only this attempt. Zero
        # means no bytes read; null snapshots/comparisons were not observed.
        self.metadata[role] = {'before': None, 'after': None}
        self.sizes['bytes_read'] = 0
        for slot in ('snapshot', 'path_binding', 'manifest_snapshot' if role == 'manifest' else 'selected_snapshot'):
            self.comparisons[slot] = None

    def observe(self, role, phase, info):
        assert role in self.ROLES and phase in ('before', 'after')
        self.metadata[role][phase] = {name: int(value) for name, value in zip(
            ('type', 'mode', 'uid', 'gid', 'links', 'size', 'device', 'inode'),
            (stat.S_IFMT(info.st_mode), stat.S_IMODE(info.st_mode), info.st_uid, info.st_gid,
             info.st_nlink, info.st_size, info.st_dev, info.st_ino))}

    def failure_bytes(self):
        assert type(self.action) is str and self.action in ('provision', 'revoke', 'live')
        assert type(self.role) is str and self.role in ('runner', 'live')
        assert type(self.subcheck) is str and self.subcheck in self.SUBCHECKS
        assert type(self.metadata) is dict and set(self.metadata) == set(self.ROLES)
        for snapshots in self.metadata.values():
            assert type(snapshots) is dict and set(snapshots) == {'before', 'after'}
            for info in snapshots.values():
                if info is not None:
                    assert type(info) is dict and set(info) == {'type', 'mode', 'uid', 'gid', 'links', 'size', 'device', 'inode'}
                    assert all(type(value) is int for value in info.values())
        assert type(self.comparisons) is dict and set(self.comparisons) == set(self.COMPARISONS)
        assert all(type(value) is bool or value is None for value in self.comparisons.values())
        assert type(self.sizes) is dict and set(self.sizes) == {'bytes_read', 'canonical_material', 'envelope', 'transport', 'entries'}
        assert all(type(value) is int or value is None for value in (*self.sizes.values(), self.worker_uid, self.worker_gid))
        raw = canonical({'version': 1, 'action': self.action, 'role': self.role, 'subcheck': self.subcheck,
                         'worker_uid': self.worker_uid, 'worker_gid': self.worker_gid,
                         'metadata': self.metadata, 'comparisons': self.comparisons, 'sizes': self.sizes,
                         'limits': {'material': MAX_MATERIAL_BYTES, 'envelope': MAX_BYTES,
                                    'transport': MAX_CREDENTIAL_INPUT_BYTES}})
        assert len(raw) <= MAX_MATERIAL_DIAGNOSTIC_BYTES
        return raw

    def write_failure(self, directory):
        # The caller supplies its already authenticated private run descriptor.
        # Supplemental evidence failure must not replace the original refusal.
        try:
            _metadata(directory, directory=True)
            raw = self.failure_bytes()
            fd = os.open('material-' + self.action + '-failure.json',
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=directory)
            with os.fdopen(fd, 'wb') as output:
                output.write(raw); output.flush(); os.fsync(output.fileno())
            os.fsync(directory)
        except Exception:
            pass


def source_inventory(preparation):
    """Fixed stdlib declaration for host/image callers; no host product install."""
    import ast
    from types import SimpleNamespace
    path = preparation.parent / 'fixture/executor/docassemble_executor/resumption_sources.py'
    declarations = {}
    for node in ast.parse(read_source_bytes(path)).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in ('SOURCE_PATHS', 'PYTHON'):
                declarations[name] = ast.literal_eval(node.value)
            elif name == 'CODE':
                assert isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) and node.value.func.id == 'Path'
                assert len(node.value.args) == 1 and not node.value.keywords
                declarations[name] = Path(ast.literal_eval(node.value.args[0]))
    assert set(declarations) == {'SOURCE_PATHS', 'PYTHON', 'CODE'}
    assert isinstance(declarations['SOURCE_PATHS'], tuple) and len(set(declarations['SOURCE_PATHS'])) == len(declarations['SOURCE_PATHS'])
    assert all(isinstance(name, str) and not Path(name).is_absolute() and '..' not in Path(name).parts for name in declarations['SOURCE_PATHS'])
    assert declarations['PYTHON'] == '/usr/share/docassemble/executor-venv/bin/python'
    assert declarations['CODE'] == Path('/opt/docassemble-control-resumption')
    # DATA declarations only: never execute any mounted/repository Python here.
    return SimpleNamespace(**declarations)


def producer_source_manifest(preparation):
    root = preparation.parent.parent
    return {name: sha(read_source_bytes(root / name)) for name in source_inventory(preparation).SOURCE_PATHS}


def source_sha256(preparation):
    names = ('playground_install_proof.py', 'playground_control_handoff.py', 'playground_control_authority.py',
             'playground_control_readiness.py', 'playground_control_resumption.py', 'playground_control_collector.py', 'playground_control_live.py',
             'playground_control_restart.py', 'playground_browser_session.py', 'playground_proof_timing.py', 'playground_exec_witness.py',
             'playground_runtime_quiescence.py', 'playground_fixture.py', 'response_payload.py', 'image_bridge_proof.py')
    files = {name: sha(read_source_bytes(preparation / name)) for name in names}
    files['run-playground-install-proof.py'] = sha(read_source_bytes(preparation.parent / 'run-playground-install-proof.py'))
    # Fixed producer/runner dependency inventory is part of every fresh chain.
    root = preparation.parent.parent
    for name in source_inventory(preparation).SOURCE_PATHS:
        files[name] = sha(read_source_bytes(root / name))
    files['proof_resources.py'] = sha(read_source_bytes(preparation.parent / 'proof_resources.py'))
    files['core_recovery_retry_proof.py'] = sha(read_source_bytes(preparation / 'core_recovery_retry_proof.py'))
    for name in ('Dockerfile', 'image-build.sh', 'package_control_resumption.py', 'playground-tooling-wheels.txt'):
        files['fixture/' + name] = sha(read_source_bytes(preparation.parent / 'fixture' / name))
    for name in ('image-construction.sh', 'materialize_wheels.py', 'generate_manifest.py'):
        files['Docker/managed/' + name] = sha(read_source_bytes(root / 'Docker/managed' / name))
    for name in ('pyproject.toml', 'uv.lock'):
        files['executor/' + name] = sha(read_source_bytes(preparation.parent / 'executor' / name))
    files['playground-generator'] = sha(read_source_bytes(root / 'docassemble_webapp/docassemble/webapp/files/savedfile.py'))
    return sha(canonical(files))


def _source_metadata(fd):
    info = os.fstat(fd)
    assert stat.S_ISREG(info.st_mode), 'untrusted source type'
    assert info.st_nlink == 1 and info.st_size <= MAX_BYTES, 'untrusted source links/size'
    return info


def read_source_bytes(path):
    """Bounded repository bytes; no aliases, but no private-proof owner/mode policy."""
    parent = _open_directory(path.parent)
    fd = None
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        before = _source_metadata(fd)
        chunks, size = [], 0
        while raw := os.read(fd, min(65536, MAX_BYTES + 1 - size)):
            chunks.append(raw)
            size += len(raw)
            assert size <= MAX_BYTES, 'source read exceeds bound'
        after = _source_metadata(fd)
        _same_path(fd, parent, path.name)
        assert (before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'source bytes changed during read'
        assert size == after.st_size, 'source read incomplete'
        named_parent = _open_directory(path.parent)
        try:
            opened, named = os.fstat(parent), os.fstat(named_parent)
            assert (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino), 'source parent replaced'
            _same_path(fd, named_parent, path.name)
        finally:
            os.close(named_parent)
        return b''.join(chunks)
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent)


def validate_binding(binding):
    assert set(binding) == BINDING_FIELDS
    assert re.fullmatch('[0-9a-f]{32}', binding['run_id'])
    assert all(re.fullmatch('[0-9a-f]{64}', binding[name]) for name in BINDING_FIELDS - {'run_id'})


def validate_proof(proof, witness):
    assert isinstance(proof, dict) and set(proof) == {'authority', 'overlay_catalog'}
    authority = proof['authority']
    assert isinstance(authority, dict) and set(authority) == AUTHORITY_FIELDS
    assert set(authority['applied']) == {'request_id', 'candidate_id', 'result_digest', 'attempt_id', 'revision_id'}
    assert all(isinstance(value, str) and 0 < len(value) <= 255 for value in authority['applied'].values())
    for name in AUTHORITY_FIELDS:
        if name.endswith('_sha256'):
            assert re.fullmatch('[0-9a-f]{64}', authority[name])
    catalog = proof['overlay_catalog']
    assert set(catalog) == {'docassemble-qualified26'}
    entry = catalog['docassemble-qualified26']
    assert set(entry) == {'owner', 'project', 'name', 'import_name', 'slot'}
    assert entry['owner'] == '1' and entry['project'] == 'default'
    assert entry['name'] == 'docassemble-qualified26' and entry['import_name'] == 'docassemble.Qualified26'
    assert re.fullmatch('[0-9a-f]{32}', entry['slot'])
    assert set(witness) == {'exit', 'sha256'} and type(witness['exit']) is int and witness['exit'] == 0
    assert re.fullmatch('[0-9a-f]{64}', witness['sha256'])


def _metadata(fd, *, directory=False, modes=(0o600,)):
    info = os.fstat(fd)
    assert info.st_uid == 0 and stat.S_IMODE(info.st_mode) in ((0o700,) if directory else modes), 'untrusted proof mode/owner'
    assert (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)), 'untrusted proof type'
    if not directory:
        assert info.st_nlink == 1 and info.st_size <= MAX_BYTES, 'untrusted proof links/size'
    return info


def _same_path(fd, parent, name):
    opened, named = os.fstat(fd), os.stat(name, dir_fd=parent, follow_symlinks=False)
    assert (opened.st_dev, opened.st_ino) == (named.st_dev, named.st_ino), 'proof path replaced'


def checked_read(parent, name, *, modes=(0o600,)):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        _metadata(fd, modes=modes)
        before = os.fstat(fd)
        chunks, size = [], 0
        while True:
            raw = os.read(fd, min(65536, MAX_BYTES + 1 - size))
            if not raw:
                break
            chunks.append(raw)
            size += len(raw)
            assert size <= MAX_BYTES, 'proof read exceeds bound'
        after = _metadata(fd, modes=modes)
        _same_path(fd, parent, name)
        assert (before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (after.st_size, after.st_mtime_ns, after.st_ctime_ns), 'proof bytes changed during read'
        return b''.join(chunks)
    finally:
        os.close(fd)


def credential_context_temporary(value):
    credential = value['credential']
    return '.terminal-credential-context-' + str(credential['issued_ns']) + '-' + str(credential['expires_ns']) + '-' + sha(canonical(value))


def credential_context_temporaries(parent):
    """Bounded protocol-name discovery; names are hints, never authentication."""
    names, count, size = [], 0, 0
    with os.scandir(parent) as entries:
        for entry in entries:
            count += 1; size += len(os.fsencode(entry.name))
            assert count <= 128 and size <= 32768, 'credential directory enumeration bound'
            if entry.name.startswith('.terminal-credential-context'):
                assert entry.name == '.terminal-credential-context' or re.fullmatch(r'\.terminal-credential-context-[1-9][0-9]{0,19}-[1-9][0-9]{0,19}-[0-9a-f]{64}', entry.name), 'foreign credential context temporary name'
                names.append(entry.name)
    assert len(names) <= 1, 'multiple credential context temporaries'
    return names


def read_credential_context(parent):
    """Only the context publisher's exact two-name hard-link window is allowed.

    General proof reads still require one link. Callers authenticate the returned
    canonical context against their run/namespace before removing this alias.
    """
    name = 'terminal-credential-context.json'
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        def metadata():
            info = os.fstat(fd)
            assert info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o600 and stat.S_ISREG(info.st_mode), 'untrusted credential context mode/owner/type'
            assert info.st_nlink in (1, 2) and info.st_size <= MAX_BYTES, 'untrusted credential context links/size'
            return info
        before = metadata()
        chunks, size = [], 0
        while raw := os.read(fd, min(65536, MAX_BYTES + 1 - size)):
            chunks.append(raw); size += len(raw)
            assert size <= MAX_BYTES, 'credential context read bound'
        after = metadata()
        _same_path(fd, parent, name)
        assert (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns, before.st_nlink) == (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns, after.st_nlink), 'credential context changed during read'
        raw = b''.join(chunks)
        alias = None
        if after.st_nlink == 2:
            value = _decode(raw)
            names = credential_context_temporaries(parent)
            assert len(names) == 1 and names[0] in ('.terminal-credential-context', credential_context_temporary(value)), 'foreign credential context alias'
            alias = names[0]
            linked = os.stat(alias, dir_fd=parent, follow_symlinks=False)
            assert (after.st_dev, after.st_ino) == (linked.st_dev, linked.st_ino) and linked.st_nlink == 2, 'foreign credential context alias'
            _same_path(fd, parent, name)
        return raw, alias
    finally:
        os.close(fd)


def private_read(path, *, modes=(0o600,)):
    """Descriptor-bound read of existing root witness/lifecycle evidence."""
    parent = _open_directory(path.parent)
    try:
        return checked_read(parent, path.name, modes=modes)
    finally:
        os.close(parent)


def _open_directory(path):
    # Resolve each component with O_NOFOLLOW, not Path.resolve().
    assert path.is_absolute() and '..' not in path.parts
    fd = os.open('/', os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _decode(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            assert key not in result, 'duplicate proof field'
            result[key] = value
        return result
    value = json.loads(raw, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(ValueError('nonfinite proof')))
    assert isinstance(value, dict) and canonical(value) == raw, 'noncanonical proof record'
    return value


class ControlHandoff:
    def __init__(self, binding, stage, base=BASE):
        assert os.geteuid() == 0, 'control handoff requires root'
        validate_binding(binding)
        assert stage in STAGES
        self.binding, self.stage, self.base = binding, stage, base
        self.parent = self.directory = self.lock = None
        self.previous = None
        self.records = {}
        self.predecessor_hash = self.started_hash = None

    def __enter__(self):
        try:
            self.parent = _open_directory(self.base.parent)
            try:
                os.mkdir(self.base.name, mode=0o700, dir_fd=self.parent)
                os.fsync(self.parent)
            except FileExistsError:
                pass  # Never chmod/chown or repair existing input.
            self.base_fd = os.open(self.base.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.parent)
            _metadata(self.base_fd, directory=True)
            if self.stage == 'control':
                os.mkdir(self.binding['run_id'], mode=0o700, dir_fd=self.base_fd)
                os.fsync(self.base_fd)
            self.directory = os.open(self.binding['run_id'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=self.base_fd)
            _metadata(self.directory, directory=True)
            self.lock = os.open('lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self.directory)
            _metadata(self.lock)
            _same_path(self.lock, self.directory, 'lock')
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            started, predecessor, _ = STAGES[self.stage]
            if predecessor:
                self.previous, self.predecessor_hash = self._completion(predecessor)
            self.started_hash = self._publish(started, {'format': 1, 'stage': self.stage, 'binding': self.binding,
                                                        'predecessor_sha256': self.predecessor_hash})
            return self
        except BaseException:
            self.__exit__()
            raise

    def _paths(self):
        _metadata(self.base_fd, directory=True)
        _metadata(self.directory, directory=True)
        _same_path(self.base_fd, self.parent, self.base.name)
        _same_path(self.directory, self.base_fd, self.binding['run_id'])
        _same_path(self.lock, self.directory, 'lock')

    def _completion(self, name):
        self._paths()
        raw = checked_read(self.directory, name)
        value = _decode(raw)
        assert set(value) == RECORD_FIELDS and value['format'] == 1 and value['binding'] == self.binding
        started, predecessor, completion = STAGES[value['stage']]
        assert completion == name
        start_raw = checked_read(self.directory, started)
        start = _decode(start_raw)
        assert start == {'format': 1, 'stage': value['stage'], 'binding': self.binding,
                         'predecessor_sha256': value['predecessor_sha256']}
        assert sha(start_raw) == value['started_sha256']
        if predecessor:
            previous, previous_hash = self._completion(predecessor)
            assert value['predecessor_sha256'] == previous_hash and value['proof'] == previous['proof'], 'changed proof chain'
        else:
            assert value['predecessor_sha256'] is None
        validate_proof(value['proof'], value['witness'])
        self.records[value['stage']] = value
        return value, sha(raw)

    def _publish(self, name, value):
        self._paths()
        raw = canonical(value)
        assert len(raw) <= MAX_BYTES
        temporary = '.pending-' + uuid.uuid4().hex
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.directory)
        try:
            with os.fdopen(fd, 'wb') as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            self._paths()
            os.link(temporary, name, src_dir_fd=self.directory, dst_dir_fd=self.directory, follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=self.directory)
            os.fsync(self.directory)
        assert checked_read(self.directory, name) == raw
        return sha(raw)

    def complete(self, proof, witness):
        validate_proof(proof, witness)
        assert proof['authority']['original_zip_sha256'] == self.binding['zip_sha256']
        started, predecessor, completion = STAGES[self.stage]
        assert sha(checked_read(self.directory, started)) == self.started_hash, 'stage start changed'
        if predecessor is not None:
            previous, predecessor_hash = self._completion(predecessor)
            assert predecessor_hash == self.predecessor_hash, 'predecessor changed during stage'
            assert proof == previous['proof'], 'successor rebased proof expectations'
        self._publish(completion, {'format': 1, 'stage': self.stage, 'binding': self.binding,
                                  'predecessor_sha256': self.predecessor_hash, 'started_sha256': self.started_hash,
                                  'proof': proof, 'witness': witness})
        self._completion(completion)

    def __exit__(self, *_):
        for attribute in ('lock', 'directory', 'base_fd', 'parent'):
            fd = getattr(self, attribute, None)
            if fd is not None:
                os.close(fd)
                setattr(self, attribute, None)
