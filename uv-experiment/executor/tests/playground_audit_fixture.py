"""Real worker-created audit in an isolated root-owned /run parent, not image proof."""
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tempfile

import pytest


def make_worker_audit(request, raw=b'original managed invocation'):
    if os.geteuid() != 0:
        pytest.skip('worker creation and strict root audit parents require native root')
    account = pwd.getpwnam(os.environ.get('DA_ENVIRONMENT_USER', 'da-environment'))
    assert account.pw_uid != 0
    temporary = tempfile.TemporaryDirectory(prefix='playground-audit-', dir='/run')
    request.addfinalizer(temporary.cleanup)
    directory = Path(temporary.name)
    # The worker creates its own file. Only this new isolated parent is
    # temporarily writable; all reads use its final strict root mode.
    directory.chmod(0o777)
    path = directory / 'audit'
    child = subprocess.run([sys.executable, '-I', '-B', '-c',
        'import os,sys;from pathlib import Path;'
        'os.setgroups([]);os.setgid(int(sys.argv[2]));os.setuid(int(sys.argv[3]));'
        'path=Path(sys.argv[1]);path.write_bytes(bytes.fromhex(sys.argv[4]));path.chmod(0o644)',
        str(path), str(account.pw_gid), str(account.pw_uid), raw.hex()],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
    directory.chmod(0o755)
    assert child.returncode == 0, 'worker audit fixture creation refused'
    assert (path.stat().st_uid, path.stat().st_gid) == (account.pw_uid, account.pw_gid)
    return path


@pytest.fixture
def worker_audit(request):
    return lambda raw=b'original managed invocation': make_worker_audit(request, raw)
