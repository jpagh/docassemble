"""Fresh restart liveness around a private historical event, never a new proof.

Expensive material verification is outside the three-attempt / fifteen-second
publication window. No product lock, observer suppression or requalification.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import time
from urllib.parse import quote

import playground_control_authority as authority
from playground_control_audit import read_audit
import playground_control_resumption as resumption
from playground_control_collector import observe_parent_boot, projection_span
from playground_control_handoff import _metadata, _open_directory, _same_path, canonical, private_read, sha, material_json, MaterialObservation
from docassemble_executor.inventory import verify_environment
from docassemble_executor.registry_builder import verify_retained
from playground_control_retained import retained_read
from docassemble_executor.roles import process_identities

ATTEMPTS = 3
WINDOW_NS = 15_000_000_000


@contextmanager
def status_span(paths):
    """Status may be atomically replaced by a healthy periodic publication.

    Retain its descriptor for this attempt; replacement is a retry candidate,
    not permission to accept its old bytes with a newer committed SQL row.
    """
    parent = _open_directory(paths.status_file.parent)
    fd = None
    try:
        fd = os.open(paths.status_file.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
        before = _metadata(fd, modes=(0o644,))
        _same_path(fd, parent, paths.status_file.name)
        raw = os.read(fd, authority.MAX_BYTES + 1)
        assert len(raw) == before.st_size and len(raw) <= authority.MAX_BYTES
        def stable():
            after = os.fstat(fd)
            assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns), 'status modified in place'
            assert after.st_uid == 0 and after.st_nlink in (0, 1), 'untrusted retained status'
            if after.st_nlink == 1:
                assert before.st_ctime_ns == after.st_ctime_ns, 'status metadata changed'
            current = _open_directory(paths.status_file.parent)
            try:
                assert (os.fstat(current).st_dev, os.fstat(current).st_ino) == (os.fstat(parent).st_dev, os.fstat(parent).st_ino)
                info = os.stat(paths.status_file.name, dir_fd=current, follow_symlinks=False)
                if (info.st_dev, info.st_ino) != (before.st_dev, before.st_ino):
                    # Authenticate replacement metadata/bytes before retrying.
                    private_read(paths.status_file, modes=(0o644,))
                    return False
                _same_path(fd, current, paths.status_file.name)
                return True
            finally:
                os.close(current)
        yield authority.captured_json(raw), stable
    finally:
        if fd is not None:
            os.close(fd)
        os.close(parent)


def verify_live_material(paths, original, *, handoff=None):
    """Use the already-qualified healthy-incarnation model, without _gates/uv."""
    observation = MaterialObservation('live', 'live') if handoff is not None else None
    if observation is not None: observation.subcheck = None
    try:
        directory = Path(os.environ['DA_DURABLE_WORK_STORE']) / original['published_bundle']['digest']
        verify_retained(directory, original['published_bundle']['digest'])
        assert authority.captured_json(retained_read(directory, original['published_bundle']['digest'], 'inventory.json', observation)) == original['published_bundle']['inventory']
        material_raw = retained_read(directory, original['published_bundle']['digest'], 'installed-material.json', observation)
        material = material_json(material_raw, observation)
        if observation is not None: observation.subcheck = 'runtime-material'
        assert verify_environment(paths.runtime_venv, original['receipt']['inventory'], material).ok, 'live installed material changed'
        if observation is not None: observation.subcheck = 'selected-sha256'
        verify_retained(directory, original['published_bundle']['digest'])
        reread = retained_read(directory, original['published_bundle']['digest'], 'installed-material.json', observation)
        if observation is not None:
            observation.subcheck = 'snapshot-stability'
            observation.comparisons['selected_snapshot'] = reread == material_raw
        assert reread == material_raw
    except Exception:
        if observation is not None and observation.subcheck is not None: observation.write_failure(handoff.directory)
        raise


class ControlLiveReader:
    """One reader admission descriptor spans both live readbacks and completion."""
    def __init__(self, handoff, preparation, paths):
        self.handoff, self.preparation, self.paths = handoff, preparation, paths
        self.original = handoff.previous['proof']['authority']
        self.previous_hosts = None
        self.admission_fd = None

    def __enter__(self):
        try:
            self.authorization, self.event = resumption.read_authorized_event(self.handoff, self.preparation)
            parent = _open_directory(self.paths.state_dir)
            try:
                self.admission_fd = os.open('admission.json', os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=parent)
                info = _metadata(self.admission_fd, modes=(0o644,))
                _same_path(self.admission_fd, parent, 'admission.json')
                assert {'device': info.st_dev, 'inode': info.st_ino} == self.event['admission_identity'], 'live admission epoch changed'
            finally:
                os.close(parent)
            assert not os.get_inheritable(self.admission_fd)
            return self
        except BaseException:
            self.__exit__()
            raise

    def __exit__(self, *_):
        if self.admission_fd is not None:
            os.close(self.admission_fd)
            self.admission_fd = None

    def _epoch(self):
        parent = _open_directory(self.paths.state_dir)
        try:
            _metadata(self.admission_fd, modes=(0o644,))
            _same_path(self.admission_fd, parent, 'admission.json')
            assert authority.captured_json(private_read(self.paths.state_dir / 'admission.json', modes=(0o644,))) == self.event['admission']
            info = os.fstat(self.admission_fd)
            return {'device': info.st_dev, 'inode': info.st_ino}
        finally:
            os.close(parent)

    def _authenticate(self):
        authorization, event = resumption.read_authorized_event(self.handoff, self.preparation)
        assert canonical(authorization) == canonical(self.authorization) and canonical(event) == canonical(self.event), 'live event changed'
        self._epoch()
        assert observe_parent_boot(self.event['boot']) == self.event['boot']
        assert process_identities(self.paths) == self.event['role_processes'], 'live role incarnation changed'

    def _sql(self, engine, prefix, service, inputs, *, deadline=None, floor=None):
        timeout = None
        if deadline is not None:
            remaining = deadline - time.monotonic_ns()
            assert remaining > 0, 'live publication window deadline'
            timeout = max(1, min(5000, remaining // 1_000_000))
        graph, hosts = authority.read_control_capture(engine, prefix, service, self.original['applied']['request_id'], timeout_ms=timeout)
        audit = read_audit(authority.AUDIT)
        current = authority.validate_captured_control_graph(graph, self.original['applied'],
            journal_raw=inputs['journal'], applied_raw=inputs['applied'], audit_raw=audit,
            expected_audit=self.original['managed_audit_sha256'], restart=True)
        resumption._protected(current, self.original)
        assert current['environment'] == self.event['authority']['environment']
        assert current['environment_full_snapshot_sha256'] == self.event['authority']['environment_full_snapshot_sha256']
        sequences = resumption._hosts(current['hosts'])
        assert sequences == resumption._hosts(hosts)
        expected = resumption._hosts(self.event['authority']['hosts'])
        assert set(sequences) == set(expected), 'live host identities changed'
        floor = expected if floor is None else floor
        assert all(sequences[name] >= floor[name] for name in floor), 'live host regressed'
        for row in hosts:
            assert row['observation']['host_id'] == row['id']
            assert type(row['observation']['host_generation']) is int and row['observation']['host_generation'] == row['generation']
            if row['id'] == self.original['claim']['host_id']:
                resumption._normal_observation(row['observation'], self.original, current['environment']['runtime_generation'])
        return graph, hosts, current, audit

    def _cut(self, current, hosts, audit, inputs, local, request, key, *, deadline=None, floor=None):
        def http(path, **kwargs):
            remaining = 5 if deadline is None else (deadline - time.monotonic_ns()) / 1_000_000_000
            assert remaining > 0, 'live publication window deadline'
            return request(path, timeout=min(5, remaining), max_bytes=authority.MAX_BYTES, **kwargs)
        terminal_code, terminal_raw = http('/api/package_update_status?request_id=' + quote(self.original['applied']['request_id'], safe=''), key=key)
        code, status_raw = http('/status.json')
        assert type(code) is int and code == 200
        ready_code, ready_raw = http('/health_check?ready=1')
        admission_identity = self._epoch()
        private_read(self.paths.run_dir / 'ready', modes=(0o600, 0o644))
        cut = {'authority': current, 'host_observations': hosts, 'local_status': local,
               'http_status': authority.captured_json(status_raw.encode()),
               'terminal_api': {'code': terminal_code, 'status': authority.captured_json(terminal_raw.encode())},
               'admission': authority.captured_json(private_read(self.paths.state_dir / 'admission.json', modes=(0o644,))),
               'admission_identity': admission_identity, 'ready': True,
               'ready_http': {'code': ready_code, 'body': ready_raw}, 'role_processes': process_identities(self.paths),
               'local_inputs_sha256': {name: sha(raw) for name, raw in inputs.items()},
               'boot': observe_parent_boot(self.event['boot'])}
        resumption.validate_resumption_live_eligibility(cut, self.event, self.original, self.authorization, audit,
                                                       previous_hosts=self.previous_hosts if floor is None else floor)
        return cut

    def _input_hashes(self):
        return self.authorization['local_inputs_sha256']

    def _accept(self, cut, audit):
        return resumption.validate_resumption_live(cut, self.event, self.original, self.authorization, audit,
                                                  previous_hosts=self.previous_hosts)

    def _material(self):
        verify_live_material(self.paths, self.original, handoff=self.handoff)

    def readback(self, engine, prefix, service, request, key, *, outer_checks=None):
        self.engine, self.prefix, self.service, self.request, self.key = engine, prefix, service, request, key
        self._authenticate()
        with projection_span(resumption) as read:
            inputs = {name: read(path)[0] for name, path in {
                'journal': self.paths.journal_file, 'applied': self.paths.applied_file,
                'reported': self.paths.state_dir / 'publication-reported.json',
                'installation_host': self.paths.state_dir / 'installation-host.json'}.items()}
            assert {name: sha(raw) for name, raw in inputs.items()} == self._input_hashes(), 'live private bytes changed'
            read(self.paths.state_dir / 'admission.json', (0o644,))
            read(self.paths.run_dir / 'ready', (0o600, 0o644))
            opening = self._sql(engine, prefix, service, inputs, floor=self.previous_hosts)
            local = authority.captured_json(private_read(self.paths.status_file, modes=(0o644,)))
            self._cut(opening[2], opening[1], opening[3], inputs, local, request, key)
            self._material()
            if outer_checks is not None:
                outer_checks()
            self._authenticate()
            deadline = time.monotonic_ns() + WINDOW_NS
            accepted = None
            for _ in range(ATTEMPTS):
                self._authenticate()
                with status_span(self.paths) as (local, stable):
                    first = self._sql(engine, prefix, service, inputs, deadline=deadline, floor=self.previous_hosts)
                    cut = self._cut(first[2], first[1], first[3], inputs, local, request, key, deadline=deadline)
                    second = self._sql(engine, prefix, service, inputs, deadline=deadline,
                                       floor=resumption._hosts(first[0]['hosts']))
                    status_stable = stable()
                self._authenticate()
                assert time.monotonic_ns() < deadline, 'live publication window deadline'
                # Only a healthy host publication can differ. Protected SQL is
                # never filtered by a global version or rebased to public data.
                assert {k: v for k, v in first[0].items() if k != 'hosts'} == {k: v for k, v in second[0].items() if k != 'hosts'}, 'live authority superseded'
                for before, after in zip(first[1], second[1], strict=True):
                    if before != after:
                        assert after['generation'] > before['generation'], 'live host observation changed without progression'
                publications = [next(row['observation'] for row in first[1] if row['id'] == self.original['claim']['host_id']),
                                cut['local_status']['publication'], cut['http_status']['publication']]
                for left in publications:
                    for right in publications:
                        if canonical(left) != canonical(right):
                            assert left['host_generation'] != right['host_generation'], 'live publication changed without progression'
                if first[0] == second[0] and canonical(first[1]) == canonical(second[1]) and status_stable and all(canonical(value) == canonical(publications[0]) for value in publications):
                    accepted = cut
                    hosts = self._accept(cut, first[3])
                    break
                # A replaced status must itself still be healthy, not merely an
                # inode change. Any unhealthy evidence refuses immediately.
                fresh = authority.captured_json(private_read(self.paths.status_file, modes=(0o644,)))
                if not status_stable:
                    assert fresh['publication']['host_generation'] > local['publication']['host_generation'], 'status replaced without periodic progression'
                self._cut(second[2], second[1], second[3], inputs, fresh, request, key, deadline=deadline)
            assert accepted is not None, 'mixed healthy periodic publication exhausted live window'
            closing = self._sql(engine, prefix, service, inputs, floor=hosts)
            fresh = authority.captured_json(private_read(self.paths.status_file, modes=(0o644,)))
            self._cut(closing[2], closing[1], closing[3], inputs, fresh, request, key, floor=hosts)
            assert resumption.read_local_inputs(self.paths) == inputs
            self._authenticate()
        self.previous_hosts = hosts
        return accepted['terminal_api']['status'], accepted['http_status']

    def continuity(self):
        """Final event/chain/boot/process/epoch fence, after witness validation.

        The caller performs the final raw audit immediately after this method,
        immediately before original handoff.complete. No uv or new proof here.
        """
        self._authenticate()
        inputs = resumption.read_local_inputs(self.paths)
        assert {name: sha(raw) for name, raw in inputs.items()} == self._input_hashes()
        private_read(self.paths.run_dir / 'ready', modes=(0o600, 0o644))
        current = self._sql(self.engine, self.prefix, self.service, inputs, floor=self.previous_hosts)
        local = authority.captured_json(private_read(self.paths.status_file, modes=(0o644,)))
        self._cut(current[2], current[1], current[3], inputs, local, self.request, self.key)
        assert resumption.read_local_inputs(self.paths) == inputs
        self._authenticate()
