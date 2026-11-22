"""Bounded proof-only runtime drain; surviving guardians retain their authority."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import time

from docassemble_executor.admission import Admission
from docassemble_executor.authority import RuntimeLock
from docassemble_executor.supervision import supervisor_config
from docassemble_executor.webapp import drain_web, start_web

RUNTIME_PROGRAMS = ('celery', 'celerysingle', 'websockets', 'nltk', 'conversion', 'watchdog')
DURABLE_PROGRAMS = ('durable-preparation', 'durable-installation')


def process_role(command):
    for marker, role in (('worker_runtime.py --kind normal', 'celery'),
                         ('worker_runtime.py --kind single', 'celerysingle'),
                         ('service_runtime.py --kind websockets', 'websockets'),
                         ('service_runtime.py --kind nltk', 'nltk'),
                         ('service_runtime.py --kind conversion', 'conversion'),
                         ('watchdog_runtime.py', 'watchdog'),
                         ('docassemble_executor.web_runtime:application', 'web'),
                         ('run-durable-work --kind preparation', 'durable-preparation'),
                         ('run-durable-work --kind installation', 'durable-installation'),
                         ('preparation_poller', 'preparation'), ('poll-installation', 'installation'),
                         ('playground_install_proof.py', 'playground-proof'),
                         ('scheduled_backup', 'cron-backup')):
        if marker in command:
            return role
    return 'unknown-runtime-holder'


def lock_holders(state_dir, proc=Path('/proc')):
    """Match held flocks, not merely open paths; fdinfo includes inherited locks."""
    locks = {}
    for name in ('runtime.lock', 'mutation.lock', 'traffic.lock'):
        try:
            info = (state_dir / name).stat()
            locks[(info.st_dev, info.st_ino)] = name
        except OSError:
            pass
    holders = []
    for directory in proc.glob('[0-9]*'):
        held = set()
        for fd in (directory / 'fd').glob('[0-9]*'):
            try:
                info = fd.stat()
                name = locks.get((info.st_dev, info.st_ino))
                if name and any(line.startswith('lock:') for line in (directory / 'fdinfo' / fd.name).read_text().splitlines()):
                    held.add(name)
            except OSError:
                pass  # A process may exit between enumeration and inspection.
        if held:
            try:
                command = (directory / 'cmdline').read_bytes().replace(b'\0', b' ').decode(errors='replace')
                ppid = int((directory / 'stat').read_text().rsplit(')', 1)[-1].split()[1])
                wchan = (directory / 'wchan').read_text().strip()
            except (OSError, ValueError, IndexError):
                continue
            holders.append({'pid': int(directory.name), 'ppid': ppid, 'role': process_role(command),
                            'locks': sorted(held), 'wchan': wchan})
    return sorted(holders, key=lambda row: row['pid'])


def diagnostics(paths, evidence, stage):
    report = {'stage': stage, 'holders': lock_holders(paths.state_dir)}
    (evidence / (stage + '-lock-holders.json')).write_text(json.dumps(report, indent=2))
    for label, command in (('procs', ['ps', '-eo', 'pid,ppid,user,stat,comm']),
                           ('sockets', ['ss', '-ltnp'])):
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)
            output = result.stdout + result.stderr
        except (OSError, subprocess.TimeoutExpired) as error:
            output = type(error).__name__
        (evidence / (stage + '-' + label + '.log')).write_text(output)
    return report


def blocked(paths, evidence, stage, reason):
    report = diagnostics(paths, evidence, stage)
    holders = ', '.join(str(row['pid']) + '/' + row['role'] + '(' + ','.join(row['locks']) + ')'
                        for row in report['holders']) or 'no surviving holder observable'
    raise RuntimeError(stage + ': ' + reason + '; holders=' + holders)


def supervisor(paths, arguments, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Supervisor deadline expired')
    return subprocess.run(['/usr/bin/supervisorctl', '-c', str(supervisor_config(paths)), *arguments],
                          capture_output=True, text=True, check=False, timeout=min(15, remaining))


def stop_programs(paths, evidence, stage, programs, deadline):
    # Already-STOPPED programs make `stop` return nonzero; the exact subsequent
    # status, not that exit code, is the quiescence assertion.
    try:
        supervisor(paths, ['stop', *programs], deadline)
        while True:
            result = supervisor(paths, ['status', *programs], deadline)
            states = {row[0]: row[1] for line in result.stdout.splitlines() if len(row := line.split()) >= 2}
            (evidence / (stage + '-programs.json')).write_text(json.dumps(states, indent=2))
            if states == dict.fromkeys(programs, 'STOPPED'):
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.05, remaining))
    except (OSError, subprocess.TimeoutExpired, TimeoutError):
        pass
    blocked(paths, evidence, stage, 'Supervisor programs did not stop: ' + ','.join(programs))


def stop_durable_programs(paths, evidence, stage, timeout=30):
    if os.environ.get('DA_DURABLE_WORK_STORE'):
        diagnostics(paths, evidence, stage + '-before-stop')
        stop_programs(paths, evidence, stage, DURABLE_PROGRAMS, time.monotonic() + timeout)


@contextmanager
def exclusive_runtime(paths, evidence, stage, timeout=60):
    deadline = time.monotonic() + timeout
    diagnostics(paths, evidence, stage + '-before-drain')
    admission = Admission(paths.state_dir)
    admission.close(stage, mode='draining')
    if os.environ.get('DA_DURABLE_WORK_STORE'):
        stop_programs(paths, evidence, stage + '-durable', DURABLE_PROGRAMS, deadline)
    if not admission.drain(max(0, deadline - time.monotonic())):
        blocked(paths, evidence, stage, 'accepted work/receiving roles did not drain')
    if not drain_web(paths, timeout=max(0, deadline - time.monotonic())):
        blocked(paths, evidence, stage, 'web guardian did not drain')
    # Stop idle wrappers too, preventing Supervisor from relaunching them when
    # admission is later prepared. Never signal a surviving accepted workload.
    stop_programs(paths, evidence, stage + '-runtime', RUNTIME_PROGRAMS, deadline)
    lock = RuntimeLock(paths.state_dir)
    while True:
        try:
            lock.__enter__()
            break
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                blocked(paths, evidence, stage, 'exclusive runtime lock did not quiesce')
            time.sleep(min(0.05, remaining))
    try:
        admission.close(stage, mode='mutating')
        yield
    finally:
        lock.__exit__(None, None, None)


def restore_runtime(paths, evidence, stage):
    # This is real role/protocol qualification, not a fabricated ready marker or
    # a published receipt. No sync, DB installation, or durable poller is started.
    from docassemble_executor.published import NormalQualificationError, open_published
    deadline = time.monotonic() + 120
    Admission(paths.state_dir).prepare()
    try:
        result = supervisor(paths, ['start', *RUNTIME_PROGRAMS], deadline)
        if result.returncode:
            blocked(paths, evidence, stage, 'normal Supervisor roles could not restart')
        start_web(paths, False)
        previous = os.environ.get('DA_ROLE_READY_TIMEOUT')
        os.environ['DA_ROLE_READY_TIMEOUT'] = str(max(0, deadline - time.monotonic()))
        try:
            open_published(paths)
        finally:
            if previous is None:
                os.environ.pop('DA_ROLE_READY_TIMEOUT', None)
            else:
                os.environ['DA_ROLE_READY_TIMEOUT'] = previous
    except (OSError, subprocess.TimeoutExpired, TimeoutError, NormalQualificationError):
        blocked(paths, evidence, stage, 'normal runtime restoration timed out or failed')
    if time.monotonic() > deadline:
        blocked(paths, evidence, stage, 'normal runtime restoration exceeded deadline')
