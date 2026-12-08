"""Same-UID /proc observation injected by construction tests, never image payload."""
import errno
import json
import os
from pathlib import Path
import sys
import time


def process_start_time(proc):
    text = (proc / 'stat').read_text()
    return int(text[text.rfind(')') + 2:].split()[19])


def uid_fields(proc):
    lines = (proc / 'status').read_text().splitlines()
    return [int(value) for value in next(line for line in lines if line.startswith('Uid:')).split()[1:]]


def namespace_identity(path):
    stat = path.stat()
    return [stat.st_dev, stat.st_ino]


def sample_installer(proc, expected_uid, executables, namespace):
    """Require stable PID lifetime, real executable inode, credentials and namespace."""
    operation = 'uid'
    lifetime = {'pid_namespace_context': namespace}
    try:
        uids = uid_fields(proc)
        if uids != [expected_uid] * 4:
            return None, None
        operation = 'start-time'
        start = process_start_time(proc)
        lifetime.update(start_time_ticks=start, uid_fields=uids)
        operation = 'executable'
        executable = os.readlink(proc / 'exe')
        if executable not in executables:
            return None, None
        actual = (proc / 'exe').stat()
        approved = Path(executable).stat()
        if (actual.st_dev, actual.st_ino) != (approved.st_dev, approved.st_ino):
            return None, {'pid': int(proc.name), 'kind': 'identity', 'operation': operation}
        operation = 'argv'
        argv = (proc / 'cmdline').read_bytes().split(b'\0')
        if b'sync' not in argv:
            return None, None
        operation = 'namespace'
        observed_namespace = namespace_identity(proc / 'ns/pid')
        if observed_namespace != namespace:
            return None, {'pid': int(proc.name), 'kind': 'identity', 'operation': operation}
        operation = 'stable-lifetime'
        if process_start_time(proc) != start or uid_fields(proc) != uids or os.readlink(proc / 'exe') != executable:
            return None, {'pid': int(proc.name), 'kind': 'race', 'operation': operation}
        return {'pid': int(proc.name), 'observed_at_ns': time.monotonic_ns(),
                'start_time_ticks': start, 'uid': uids[1], 'uid_fields': uids,
                'executable': executable, 'executable_device': actual.st_dev, 'executable_inode': actual.st_ino,
                'pid_namespace': observed_namespace,
                'argv': [item.decode() for item in argv if item in (b'sync', b'--frozen', b'--no-build')],
                'argv_evidence_filtered': True}, None
    except OSError as error:
        visibility_at_ns = time.monotonic_ns()
        kind = 'race' if error.errno in (errno.ENOENT, errno.ESRCH) else 'permission' if error.errno in (errno.EACCES, errno.EPERM) else 'io'
        if kind == 'permission' and 'start_time_ticks' in lifetime:
            try:
                lifetime['stable_credentials_and_start'] = process_start_time(proc) == start and uid_fields(proc) == uids
                try:
                    lifetime['pid_namespace'] = namespace_identity(proc / 'ns/pid')
                except OSError as namespace_error:
                    lifetime['namespace_visibility_errno'] = namespace_error.errno
            except OSError:
                lifetime['stable_credentials_and_start'] = False
        return None, {'pid': int(proc.name), 'kind': kind, 'operation': operation, 'errno': error.errno, 'visibility_at_ns': visibility_at_ns, **lifetime}
    except (ValueError, StopIteration) as error:
        return None, {'pid': int(proc.name), 'kind': 'malformed', 'operation': operation, 'error': str(error)}


def qualify_visibility_transitions(report, expected_uid):
    observations = report['observations']
    assert observations, 'no genuine installer observations'
    assert expected_uid != 0
    assert all(row['uid_fields'] == [expected_uid] * 4 and row['uid'] == expected_uid
               and '--frozen' in row['argv'] and '--no-build' in row['argv'] for row in observations)
    transitions = []
    for error in report['errors']:
        if error['kind'] == 'race':
            continue
        assert error['kind'] == 'permission' and error['errno'] in (errno.EACCES, errno.EPERM), error
        assert error.get('stable_credentials_and_start') is True, error
        matching = [row for row in observations
                    if row['pid'] == error['pid'] and row['start_time_ticks'] == error.get('start_time_ticks')
                    and row['uid_fields'] == error.get('uid_fields')
                    and row['pid_namespace'] == error.get('pid_namespace_context')
                    and row['observed_at_ns'] > error['visibility_at_ns']
                    and ('pid_namespace' not in error or row['pid_namespace'] == error['pid_namespace'])]
        assert matching, {'unresolved_visibility': error}
        transitions.append(error)
    return transitions


def run_observer(directory, expected_uid, executables):
    assert os.getuid() == os.geteuid() == expected_uid != 0
    directory = Path(directory)
    assert directory.stat().st_uid == expected_uid and directory.stat().st_mode & 0o777 == 0o700
    namespace = namespace_identity(Path('/proc/self/ns/pid'))
    observations = []
    errors = []
    # Readiness follows initialization, before the parent starts the real installer.
    ready = {'observer_pid': os.getpid(), 'observer_uid': os.geteuid(),
             'observer_start_time_ticks': process_start_time(Path('/proc/self')),
             'pid_namespace': namespace}
    (directory / 'ready.json').write_text(json.dumps(ready))
    while not (directory / 'stop').exists():
        for proc in Path('/proc').glob('[0-9]*'):
            row, error = sample_installer(proc, expected_uid, executables, namespace)
            if row is not None:
                observations.append(row)
            if error is not None:
                errors.append(error)
        time.sleep(0.005)
    (directory / 'result.json').write_text(json.dumps({'readiness': ready, 'observations': observations, 'errors': errors}))


if __name__ == '__main__':
    os.umask(0o077)
    run_observer(Path(sys.argv[1]), int(sys.argv[2]), json.loads(sys.argv[3]))
