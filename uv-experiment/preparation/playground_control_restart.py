"""Event-independent qualified restart with coherent post-boot continuity.

Original installation authority is never rebased. Boot/admission/role anchors
start at this reader's post-restart entry, not at first normal admission.
"""
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
from urllib.parse import quote

import playground_control_authority as authority
import playground_control_resumption as resumption
from playground_control_audit import audit_span, read_audit
from playground_control_collector import projection_span
from playground_control_handoff import (
    _decode, _metadata, _open_directory, _same_path, canonical, checked_read,
    private_read, sha, source_sha256,
)
from playground_control_live import ControlLiveReader, verify_live_material
from playground_control_runner import current_boot
from docassemble_executor.roles import process_identities

PREFLIGHT = 'restart-preflight.json'
WITNESS = Path('/tmp/playground-root-witness')


def canonical_runtime_paths(paths):
    """Normalize only Debian's authenticated /var/run -> /run proof-read alias.

    Keep the global no-follow walker and all product paths unchanged. Other
    aliases, writable parents, replacement targets or non-root metadata refuse.
    """
    from dataclasses import replace
    fields = ('run_dir', 'status_file', 'repair_request_file')
    alias = Path('/var/run')
    affected = {field: getattr(paths, field) for field in fields
                if alias == getattr(paths, field) or alias in getattr(paths, field).parents}
    if not affected:
        return paths, None
    def identity(info):
        return {'device': info.st_dev, 'inode': info.st_ino, 'uid': info.st_uid,
                'gid': info.st_gid, 'mode': stat.S_IMODE(info.st_mode)}
    parent = _open_directory(Path('/var'))
    target = None
    try:
        parent_info = os.fstat(parent)
        assert parent_info.st_uid == parent_info.st_gid == 0 and stat.S_IMODE(parent_info.st_mode) == 0o755, 'runtime alias parent untrusted'
        link = os.stat('run', dir_fd=parent, follow_symlinks=False)
        assert stat.S_ISLNK(link.st_mode) and link.st_uid == link.st_gid == 0 and link.st_nlink == 1, 'runtime alias untrusted'
        assert os.readlink('run', dir_fd=parent) == '/run', 'runtime alias target changed'
        target = _open_directory(Path('/run'))
        info = os.fstat(target)
        assert info.st_uid == info.st_gid == 0 and stat.S_IMODE(info.st_mode) == 0o755, 'runtime alias target untrusted'
        # Reopen both parents and the symlink, not an unconstrained resolution.
        with_parent = _open_directory(Path('/var'))
        with_target = None
        try:
            with_target = _open_directory(Path('/run'))
            assert identity(os.fstat(with_parent)) == identity(parent_info)
            assert identity(os.fstat(with_target)) == identity(info)
            reread = os.stat('run', dir_fd=with_parent, follow_symlinks=False)
            assert identity(reread) == identity(link) and reread.st_ctime_ns == link.st_ctime_ns and reread.st_nlink == 1
            assert os.readlink('run', dir_fd=with_parent) == '/run'
        finally:
            os.close(with_parent)
            if with_target is not None:
                os.close(with_target)
        binding = {'parent': identity(parent_info), 'link': identity(link), 'target': identity(info),
                   'link_ctime_ns': link.st_ctime_ns, 'destination': '/run'}
        rewritten = {field: Path('/run') / path.relative_to(alias) for field, path in affected.items()}
        return replace(paths, **rewritten), binding
    finally:
        if target is not None:
            os.close(target)
        os.close(parent)


def managed_surface(paths):
    return {'manifest_sha256': sha(paths.manifest_file.read_bytes()),
            'bundle_hashes': {str(path): sha(path.read_bytes())
                              for path in paths.bundles_dir.rglob('*') if path.is_file()}}


def original_chain(handoff, preparation):
    previous, checkpoint_hash = handoff._completion('checkpoint-complete.json')
    assert previous['proof'] == handoff.previous['proof']
    assert checkpoint_hash == handoff.predecessor_hash
    assert source_sha256(preparation) == handoff.binding['source_sha256'], 'restart proof source changed'
    assert handoff.binding['container_id'].startswith(Path('/etc/hostname').read_text().strip())
    for stage, record in handoff.records.items():
        assert sha(private_read(WITNESS / (stage + '.jsonl'))) == record['witness']['sha256'], 'restart predecessor witness changed'
    return checkpoint_hash, sha(canonical(previous['proof']))


def preflight(binding, incarnation, preparation, paths, engine, prefix, service):
    """Read-only checkpoint preflight: no arm, collector credential or boot hook."""
    paths, runtime_path_binding = canonical_runtime_paths(paths)
    with resumption.ControlResumptionChain(binding) as chain:
        checkpoint_hash, proof_hash = original_chain(chain, preparation)
        original = chain.previous['proof']['authority']
        with projection_span(resumption) as read, audit_span(authority.AUDIT) as audit:
            inputs = {name: read(path)[0] for name, path in {
                'journal': paths.journal_file, 'applied': paths.applied_file,
                'reported': paths.state_dir / 'publication-reported.json',
                'installation_host': paths.state_dir / 'installation-host.json'}.items()}
            opening, _ = authority.read_control_capture(engine, prefix, service, original['applied']['request_id'])
            current = authority.validate_captured_control_graph(
                opening, original['applied'], journal_raw=inputs['journal'], applied_raw=inputs['applied'],
                audit_raw=audit, expected_audit=original['managed_audit_sha256'])
            assert current == original, 'restart preflight original authority changed'
            assert original['claim']['host_id'] not in resumption._hosts(original['hosts'])
            hashes = resumption._local_identity(inputs, original)
            _, ready = read(paths.run_dir / 'ready', (0o600, 0o644))
            ready_metadata = [ready.st_dev, ready.st_ino, ready.st_size, ready.st_mtime_ns, ready.st_ctime_ns]
            surface = managed_surface(paths)
            boot = current_boot()
            closing, _ = authority.read_control_capture(engine, prefix, service, original['applied']['request_id'])
            assert opening == closing, 'restart preflight SQL superseded'
            assert resumption.read_local_inputs(paths) == inputs
            assert original_chain(chain, preparation) == (checkpoint_hash, proof_hash)
            chain._publish(PREFLIGHT, {'format': 1, 'binding': binding, 'incarnation': incarnation,
                'checkpoint_sha256': checkpoint_hash, 'proof_sha256': proof_hash,
                'preboot': boot, 'local_inputs_sha256': hashes,
                'environment_snapshot': opening['environment']['snapshot'], 'managed_surface_sha256': sha(canonical(surface)),
                'ready_metadata': ready_metadata, 'runtime_path_binding': runtime_path_binding})


class ControlRestartReader(ControlLiveReader):
    """Reuse the bounded SQL/status bracket, with explicit non-event anchors."""
    def __init__(self, handoff, preparation, paths):
        self.original_paths = paths
        normalized, self.runtime_path_binding = canonical_runtime_paths(paths)
        super().__init__(handoff, preparation, normalized)

    def __enter__(self):
        self.deadline = time.monotonic() + 570
        self.ready_fd = None
        self.cuts = []
        self.completing = False
        self.outer_checks = None
        try:
            self.preflight_raw = checked_read(self.handoff.directory, PREFLIGHT)
            self.preflight = _decode(self.preflight_raw)
            assert set(self.preflight) == {'format', 'binding', 'incarnation', 'checkpoint_sha256',
                'proof_sha256', 'preboot', 'local_inputs_sha256', 'environment_snapshot', 'managed_surface_sha256', 'ready_metadata', 'runtime_path_binding'}
            assert self.preflight['format'] == 1 and self.preflight['binding'] == self.handoff.binding
            assert self.runtime_path_binding == self.preflight['runtime_path_binding'], 'runtime alias binding changed'
            assert self.preflight['incarnation']['container_id'] == self.handoff.binding['container_id']
            assert original_chain(self.handoff, self.preparation) == (
                self.preflight['checkpoint_sha256'], self.preflight['proof_sha256'])
            self.boot = current_boot()
            before = self.preflight['preboot']
            assert self.boot['executable'] == before['executable']
            assert any(self.boot[name] != before[name] for name in ('kernel_boot_id', 'pid_namespace', 'pid1_start_tick')), 'restart preboot replay'
            self.roles = process_identities(self.paths)
            resumption._processes(self.roles)
            assert all(int(tick) >= int(self.boot['pid1_start_tick']) for pairs in self.roles.values() for _, tick in pairs)
            for field, path, modes in (
                    ('admission_fd', self.paths.state_dir / 'admission.json', (0o644,)),
                    ('ready_fd', self.paths.run_dir / 'ready', (0o600, 0o644))):
                parent = _open_directory(path.parent)
                try:
                    fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
                    setattr(self, field, fd)
                    _metadata(fd, modes=modes)
                    _same_path(fd, parent, path.name)
                    assert not os.get_inheritable(fd)
                finally:
                    os.close(parent)
            self.admission = authority.captured_json(private_read(self.paths.state_dir / 'admission.json', modes=(0o644,)))
            assert self.admission == {'mode': 'open', 'detail': 'verified service', 'consumers': True}
            self.ready_metadata = self._ready()
            assert list(self.ready_metadata) != self.preflight['ready_metadata'], 'restart ready marker was not refreshed'
            self._authenticate()
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_):
        if getattr(self, 'ready_fd', None) is not None:
            os.close(self.ready_fd)
            self.ready_fd = None
        super().__exit__()

    def _input_hashes(self):
        return self.preflight['local_inputs_sha256']

    def _ready(self):
        parent = _open_directory(self.paths.run_dir)
        try:
            info = _metadata(self.ready_fd, modes=(0o600, 0o644))
            _same_path(self.ready_fd, parent, 'ready')
            return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        finally:
            os.close(parent)

    def _epoch(self):
        parent = _open_directory(self.paths.state_dir)
        try:
            info = _metadata(self.admission_fd, modes=(0o644,))
            _same_path(self.admission_fd, parent, 'admission.json')
            assert authority.captured_json(private_read(self.paths.state_dir / 'admission.json', modes=(0o644,))) == self.admission
            assert self._ready() == self.ready_metadata, 'restart ready marker changed'
            return {'device': info.st_dev, 'inode': info.st_ino}
        finally:
            os.close(parent)

    def _authenticate(self):
        assert time.monotonic() < self.deadline, 'restart proof deadline'
        assert original_chain(self.handoff, self.preparation) == (
            self.preflight['checkpoint_sha256'], self.preflight['proof_sha256'])
        assert checked_read(self.handoff.directory, PREFLIGHT) == self.preflight_raw
        normalized, path_binding = canonical_runtime_paths(self.original_paths)
        assert normalized == self.paths and path_binding == self.runtime_path_binding, 'runtime alias binding changed'
        self._epoch()
        assert current_boot() == self.boot, 'restart boot changed'
        assert process_identities(self.paths) == self.roles, 'restart role incarnation changed'

    def _sql(self, engine, prefix, service, inputs, *, deadline=None, floor=None):
        remaining = (self.deadline - time.monotonic()) * 1000
        if deadline is not None:
            remaining = min(remaining, (deadline - time.monotonic_ns()) / 1_000_000)
        assert remaining > 0, 'restart SQL deadline'
        graph, hosts = authority.read_control_capture(engine, prefix, service,
            self.original['applied']['request_id'], timeout_ms=max(1, min(5000, int(remaining))))
        audit = read_audit(authority.AUDIT)
        current = authority.validate_captured_control_graph(graph, self.original['applied'],
            journal_raw=inputs['journal'], applied_raw=inputs['applied'], audit_raw=audit,
            expected_audit=self.original['managed_audit_sha256'], restart=True)
        resumption._protected(current, self.original)
        snapshot = dict(self.preflight['environment_snapshot'])
        snapshot['boot_previous_runtime'] = snapshot['runtime']
        snapshot['last_normally_verified'] = snapshot['runtime']
        assert graph['environment']['snapshot'] == snapshot, 'restart boot snapshot transformation changed'
        sequences = resumption._hosts(current['hosts'])
        assert sequences == resumption._hosts(hosts)
        expected = dict(resumption._hosts(self.original['hosts']), **{self.original['claim']['host_id']: 2})
        assert set(sequences) == set(expected), 'restart host identities changed'
        floor = expected if floor is None else floor
        assert all(sequences[name] >= floor[name] for name in floor), 'restart host regressed'
        for row in hosts:
            assert row['observation']['host_id'] == row['id']
            assert type(row['observation']['host_generation']) is int and row['observation']['host_generation'] == row['generation']
            if row['id'] == self.original['claim']['host_id']:
                resumption._normal_observation(row['observation'], self.original, current['environment']['runtime_generation'])
        return graph, hosts, current, audit

    def _validate_cut(self, cut, audit, *, floor=None, coherent=True):
        assert set(cut) == resumption.CUT_FIELDS
        hosts = resumption._cut(cut, self.original, self.preflight, audit, coherent=coherent)
        assert cut['boot'] == self.boot and cut['role_processes'] == self.roles
        assert cut['admission_identity'] == self._epoch()
        claim_host = self.original['claim']['host_id']
        assert hosts[claim_host] >= 2
        floor = self.previous_hosts if floor is None else floor
        if floor is not None:
            assert set(hosts) == set(floor)
            assert all(hosts[name] >= value for name, value in floor.items()), 'restart host regressed'
            assert all(projection['publication']['host_generation'] >= floor[claim_host]
                       for projection in (cut['local_status'], cut['http_status']))
        for projection in (cut['local_status'], cut['http_status']):
            for name, value in {'reconciliation': 'resumed-normal', 'local_receipt_bound': True,
                'local_applied_revision_id': self.original['applied']['revision_id'],
                'local_attempt_id': self.original['applied']['attempt_id']}.items():
                assert projection[name] == value and type(projection[name]) is type(value), 'restart boot receipt binding changed'
        return hosts

    def _validate_projection(self, cut, projection, audit, *, local, floor=None):
        """Only role equality may wait; no invalid observation may be discarded."""
        http_projection = projection
        if local:
            # Local files lack these HTTP-only fields. Keep the captured transport
            # evidence, without filling or overriding any other projection field.
            http_projection = dict({name: cut['http_status'][name]
                                    for name in ('controller_alive', 'admission')}, **projection)
        projection_cut = dict(cut, local_status=projection, http_status=http_projection,
                              role_processes=projection['role_processes'])
        resumption._cut(projection_cut, self.original, self.preflight, audit, coherent=False)
        floor = self.previous_hosts if floor is None else floor
        if floor is not None:
            assert projection['publication']['host_generation'] >= floor[self.original['claim']['host_id']]
        for name, value in {'reconciliation': 'resumed-normal', 'local_receipt_bound': True,
            'local_applied_revision_id': self.original['applied']['revision_id'],
            'local_attempt_id': self.original['applied']['attempt_id']}.items():
            assert projection[name] == value and type(projection[name]) is type(value), 'restart boot receipt binding changed'

    def _cut(self, current, hosts, audit, inputs, local, request, key, *, deadline=None, floor=None):
        def http(path, **kwargs):
            remaining = self.deadline - time.monotonic()
            if deadline is not None:
                remaining = min(remaining, (deadline - time.monotonic_ns()) / 1_000_000_000)
            assert remaining > 0, 'restart HTTP deadline'
            return request(path, timeout=min(5, remaining), max_bytes=authority.MAX_BYTES, **kwargs)
        terminal_code, terminal_raw = http('/api/package_update_status?request_id=' + quote(self.original['applied']['request_id'], safe=''), key=key)
        code, status_raw = http('/status.json')
        assert type(code) is int and code == 200
        ready_code, ready_raw = http('/health_check?ready=1')
        cut = {'authority': current, 'host_observations': hosts, 'local_status': local,
            'http_status': authority.captured_json(status_raw.encode()),
            'terminal_api': {'code': terminal_code, 'status': authority.captured_json(terminal_raw.encode())},
            'admission': authority.captured_json(private_read(self.paths.state_dir / 'admission.json', modes=(0o644,))),
            'admission_identity': self._epoch(), 'ready': True, 'ready_http': {'code': ready_code, 'body': ready_raw},
            'role_processes': process_identities(self.paths), 'boot': current_boot(),
            'local_inputs_sha256': {name: sha(raw) for name, raw in inputs.items()}}
        # A periodic status refresh may lag the already-anchored live roles.
        status_deadline = min(self.deadline, time.monotonic() + 15)
        if deadline is not None:
            status_deadline = min(status_deadline, time.monotonic() +
                                  (deadline - time.monotonic_ns()) / 1_000_000_000)
        assert cut['role_processes'] == self.roles, 'restart role incarnation changed'
        self._validate_projection(cut, cut['local_status'], audit, local=True, floor=floor)
        self._validate_projection(cut, cut['http_status'], audit, local=False, floor=floor)
        for _ in range(3):
            assert cut['role_processes'] == self.roles, 'restart role incarnation changed'
            if all(projection['role_processes'] == cut['role_processes']
                   for projection in (cut['local_status'], cut['http_status'])):
                break
            remaining = status_deadline - time.monotonic()
            assert remaining > 0, 'restart proof-side status roles did not converge'
            time.sleep(min(1, remaining))
            assert time.monotonic() < status_deadline, 'restart proof-side status roles did not converge'
            fresh = authority.captured_json(private_read(self.paths.status_file, modes=(0o644,)))
            self._validate_projection(cut, fresh, audit, local=True, floor=floor)
            cut['local_status'] = fresh
            remaining = status_deadline - time.monotonic()
            assert remaining > 0, 'restart proof-side status roles did not converge'
            code, status_raw = request('/status.json', timeout=min(5, remaining), max_bytes=authority.MAX_BYTES)
            assert type(code) is int and code == 200
            fresh = authority.captured_json(status_raw.encode())
            self._validate_projection(cut, fresh, audit, local=False, floor=floor)
            cut['http_status'] = fresh
            cut['role_processes'] = process_identities(self.paths)
            assert time.monotonic() < status_deadline, 'restart proof-side status roles did not converge'
        assert cut['role_processes'] == self.roles, 'restart role incarnation changed'
        assert all(projection['role_processes'] == cut['role_processes']
                   for projection in (cut['local_status'], cut['http_status'])), 'restart proof-side status roles did not converge'
        self._validate_cut(cut, audit, floor=floor, coherent=False)
        return cut

    def _accept(self, cut, audit):
        hosts = self._validate_cut(cut, audit)
        if self.completing:
            return hosts
        assert len(self.cuts) < 2
        self.cuts.append(cut)
        self.handoff._publish('restart-cut-' + str(len(self.cuts)) + '.json', cut)
        return hosts

    def _material(self):
        remaining = self.deadline - time.monotonic()
        assert remaining > 0
        result = subprocess.run([sys.executable, str(Path(__file__)), 'material'],
            input=canonical({'original': self.original, 'surface_sha256': self.preflight['managed_surface_sha256']}).decode(),
            capture_output=True, text=True, timeout=min(120, remaining), check=False)
        assert result.returncode == 0, 'restart material verification refused'

    def bounded_request(self, path, *args, timeout=125, **kwargs):
        remaining = self.deadline - time.monotonic()
        assert remaining > 0, 'restart HTTP deadline'
        return self.request(path, *args, timeout=min(timeout, max(0.001, remaining)), **kwargs)

    def readback(self, engine, prefix, service, request, key, *, outer_checks=None):
        self.outer_checks = outer_checks
        return super().readback(engine, prefix, service, request, key, outer_checks=outer_checks)

    def continuity(self):
        assert len(self.cuts) == 2
        self.completing = True
        try:
            super().readback(self.engine, self.prefix, self.service, self.request, self.key,
                             outer_checks=self.outer_checks)
        finally:
            self.completing = False
        for index, cut in enumerate(self.cuts, 1):
            assert checked_read(self.handoff.directory, 'restart-cut-' + str(index) + '.json') == canonical(cut)
        self.handoff._publish('restart-continuity.json', {
            'format': 1, 'binding': self.handoff.binding, 'checkpoint_sha256': self.preflight['checkpoint_sha256'],
            'proof_sha256': self.preflight['proof_sha256'], 'preflight_sha256': sha(self.preflight_raw),
            'cuts_sha256': [sha(canonical(cut)) for cut in self.cuts], 'boot': self.boot,
            'admission_identity': self._epoch(), 'role_processes': self.roles,
            'first_resumption_capture': 'deferred-not-asserted'})
        self._authenticate()


if __name__ == '__main__':
    from docassemble_executor.paths import ExecutorPaths
    paths = ExecutorPaths.from_env()
    data = authority.captured_json(sys.stdin.buffer.read(authority.MAX_BYTES + 1))
    if sys.argv[1] == 'material':
        verify_live_material(paths, data['original'])
        assert sha(canonical(managed_surface(paths))) == data['surface_sha256'], 'restart managed manifest/bundles changed'
    else:
        assert sys.argv[1] == 'preflight'
        from image_bridge_proof import database
        from docassemble.base.managed_preparation import Preparation
        engine, prefix = database()
        preflight(data['binding'], data['incarnation'], Path(__file__).parent,
                  paths, engine, prefix, Preparation(engine, lambda *_: True, prefix))
