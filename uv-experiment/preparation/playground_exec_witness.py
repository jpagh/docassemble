"""Root-only Linux exec witness for the disposable normal-image Playground proof.

Observe actual kernel exec stops and exits, not web-authored diagnostics. Requires
SYS_PTRACE in the proof container; it does not modify application executables,
managed audit writers or production lifecycle authority.
"""
import ctypes
import json
import os
import signal
import sys
import time
from pathlib import Path

SEIZE, INTERRUPT, CONT, DETACH = 0x4206, 0x4207, 7, 17
TRACE_OPTIONS = 2 | 4 | 8 | 16 | 64  # fork, vfork, clone, exec, exit
GET_EVENT_MESSAGE = 0x4201
WALL = 0x40000000
UV = Path('/usr/local/libexec/uv-pinned')


def collect(output):
    if os.geteuid() != 0:
        raise PermissionError('kernel exec witness requires root')
    output.parent.mkdir(mode=0o700, exist_ok=True)
    info = output.parent.stat()
    if info.st_uid != 0 or info.st_mode & 0o077 or output.parent.is_symlink():
        raise PermissionError('private root witness directory required')
    libc = ctypes.CDLL(None, use_errno=True)
    libc.ptrace.restype = ctypes.c_long
    def trace(operation, pid, data=0):
        result = libc.ptrace(operation, pid, None, ctypes.c_void_p(data))
        if result == -1:
            raise OSError(ctypes.get_errno(), 'ptrace failed', str(pid))
        return result
    tracked, commands = set(), {}
    for status in Path('/proc').glob('[0-9]*/status'):
        try:
            pid = int(status.parent.name)
            uid = status.read_text().split('Uid:')[1].split()[1]
            command = (status.parent / 'cmdline').read_bytes()
            if uid != '33' or b'gunicorn' not in command:
                continue
            for task in (status.parent / 'task').iterdir():
                tid = int(task.name)
                trace(SEIZE, tid, TRACE_OPTIONS)
                tracked.add(tid)
        except FileNotFoundError:
            continue
    if not tracked:
        raise RuntimeError('no normal web process to observe')
    stopped = False
    def stop(*args):
        nonlocal stopped
        stopped = True
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    deadline = time.monotonic() + 600
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as evidence:
        print('READY', flush=True)
        try:
            while tracked and not stopped and time.monotonic() < deadline:
                try:
                    pid, status = os.waitpid(-1, os.WNOHANG | WALL)
                except ChildProcessError:
                    break
                if not pid:
                    time.sleep(0.005)
                    continue
                if os.WIFEXITED(status) or os.WIFSIGNALED(status):
                    tracked.discard(pid)
                    if pid in commands:
                        row = commands.pop(pid)
                        row['exit'] = os.waitstatus_to_exitcode(status)
                        evidence.write(json.dumps(row) + '\n')
                        evidence.flush()
                    continue
                event = status >> 16
                sig = os.WSTOPSIG(status)
                if event in (1, 2, 3):
                    child = ctypes.c_ulong()
                    trace(GET_EVENT_MESSAGE, pid, ctypes.addressof(child))
                    tracked.add(child.value)
                elif event == 4:
                    proc = Path('/proc') / str(pid)
                    if (proc / 'exe').resolve() == UV:
                        argv = [part.decode() for part in (proc / 'cmdline').read_bytes().split(b'\0') if part]
                        commands[pid] = {'pid': pid, 'argv': argv,
                            'uid': int((proc / 'status').read_text().split('Uid:')[1].split()[1]),
                            'executable': str((proc / 'exe').resolve()), 'witness_uid': os.geteuid()}
                trace(CONT, pid, 0 if event or sig in (signal.SIGTRAP, signal.SIGSTOP) else sig)
        finally:
            # Seize adds no persistent application hooks; leave every tracee free.
            for pid in tracked.copy():
                try:
                    trace(INTERRUPT, pid)
                except ProcessLookupError:
                    tracked.discard(pid)
            while tracked:
                try:
                    pid, status = os.waitpid(-1, WALL)
                except ChildProcessError:
                    break
                tracked.discard(pid)
                if os.WIFSTOPPED(status):
                    trace(DETACH, pid)
            if commands:
                raise RuntimeError('observed uv command was not reaped before witness shutdown')


if __name__ == '__main__':
    collect(Path(sys.argv[1]))
