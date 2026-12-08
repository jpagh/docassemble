"""Bounded rollback-proof coordination; never retry installation work."""
from collections.abc import Callable, Iterable
import os
from pathlib import Path
import time

from docassemble_executor.authority import MutationLockBusy
from docassemble_executor.installation import InstallationBusy, InstallationPoller


def lock_holders(state_dir: Path, *, pids: Iterable[int] | None = None) -> dict:
    """Read matching namespace-local lock metadata, never infer absent authority."""
    lock = (state_dir / 'mutation.lock').stat()  # Identity failures remain fatal.
    holders, unavailable, records = [], [], []
    if pids is None:
        try:
            lines = Path('/proc/locks').read_text().splitlines()
        except (PermissionError, FileNotFoundError) as error:
            unavailable.append({'source': '/proc/locks', 'error': type(error).__name__})
            lines = []
        for line in lines:
            fields = line.split()
            if '->' in fields:
                fields.remove('->')
            if len(fields) < 6 or fields[1] != 'FLOCK':
                continue
            major, minor, inode = fields[5].split(':')
            if (int(major, 16), int(minor, 16), int(inode)) == (os.major(lock.st_dev), os.minor(lock.st_dev), lock.st_ino):
                records.append({'pid': int(fields[4]), 'record': line})
        # A dead original owner can leave inherited open descriptions behind.
        # Only that inconclusive case needs the wider namespace-local fd scan.
        candidates = {record['pid'] for record in records if record['pid'] > 0}
    else:
        candidates = set(pids)  # Native tests inspect only their own subprocesses.

    def inspect(pid):
        process = Path('/proc') / str(pid)
        try:
            start = process.joinpath('stat').read_text().rpartition(')')[2].split()
            locks = []
            for fd in process.joinpath('fd').iterdir():
                try:
                    metadata = fd.stat()
                    if (metadata.st_dev, metadata.st_ino) != (lock.st_dev, lock.st_ino):
                        continue
                    entries = [line for line in (process / 'fdinfo' / fd.name).read_text().splitlines()
                               if line.startswith('lock:')]
                    if entries:
                        locks.append({'fd': int(fd.name), 'records': entries})
                except (PermissionError, FileNotFoundError, ProcessLookupError) as error:
                    unavailable.append({'pid': pid, 'fd': fd.name, 'error': type(error).__name__})
            if locks:
                executable = os.readlink(process / 'exe')
                end = process.joinpath('stat').read_text().rpartition(')')[2].split()
                if start[19] != end[19]:
                    unavailable.append({'pid': pid, 'error': 'pid-reused'})
                    return
                holders.append({'pid': pid, 'parent_pid': int(start[1]),
                                'start_time_ticks': int(start[19]),
                                'executable': executable, 'fd_locks': locks})
        except (PermissionError, FileNotFoundError, ProcessLookupError) as error:
            unavailable.append({'pid': pid, 'error': type(error).__name__})

    for pid in sorted(candidates):
        inspect(pid)
    if pids is None and records and not holders:
        for process in Path('/proc').iterdir():
            if process.name.isdigit() and int(process.name) not in candidates:
                inspect(int(process.name))
    return {'device': lock.st_dev, 'inode': lock.st_ino, 'kernel_locks': records,
            'holders': holders, 'unavailable': unavailable,
            'identification': ('identified' if holders and candidates.issubset({h['pid'] for h in holders})
                               else 'inconclusive')}


def run_once_after_contention(poller: InstallationPoller, *, observe: Callable[[], dict],
                              record: Callable[[dict], None], wait_seconds: float = 30) -> str:
    """Wait only for the specific outer acquisition refusal, on one pending attempt."""
    deadline = time.monotonic() + wait_seconds
    started = time.monotonic()
    pending = observe()
    while True:
        if observe() != pending:
            raise AssertionError('rollback acquisition pending state changed')
        try:
            return poller.run_once()
        except InstallationBusy as error:
            # Source translates ONLY outer MutationLockBusy before any work.
            # Do not absorb an inner exception that merely shares its spelling.
            if not isinstance(error.__context__, MutationLockBusy):
                raise
            current = observe()
            if current != pending:
                raise AssertionError('rollback acquisition pending state changed')
            record({'elapsed_seconds': time.monotonic() - started, 'pending': current})
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('rollback acquisition deadline exceeded') from error
            time.sleep(min(0.05, remaining))
