"""Overlay subprocess environment, deadline, pinned argv and caller authority."""
import os
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from playground_overlay_fixture import adapter


@pytest.mark.parametrize('timeout', [False, True])
def test_playground_overlay_command_scrubs_env_retains_authority_and_reaps(tmp_path, monkeypatch, timeout):
    import sys

    from docassemble_executor import authority, capabilities
    monkeypatch.setitem(sys.modules, 'docassemble.webapp.config', SimpleNamespace())
    core = adapter()
    root = tmp_path / 'scratch'
    root.mkdir(mode=0o700)
    monkeypatch.setenv('DA_PLAYGROUND_OVERLAY_ENABLED', 'true')
    monkeypatch.setenv('DA_PLAYGROUND_SITE', str(root))
    (tmp_path / 'state').mkdir()
    (tmp_path / 'state/runtime.lock').touch()
    monkeypatch.setenv('DA_MANAGED_STATE_DIR', str(tmp_path / 'state'))
    for name in ('UV_INDEX_URL', 'UV_PROJECT_ENVIRONMENT', 'PYTHONPATH', 'AWS_SECRET_ACCESS_KEY', 'PIP_CONFIG_FILE'):
        monkeypatch.setenv(name, 'must-not-inherit')
    instance = core.Overlay(owner_uid=os.getuid(), sites=[])
    events = []
    @contextmanager
    def lock(*args, **kwargs):
        assert kwargs == {'shared': True}
        yield 41
    @contextmanager
    def accept(name):
        assert name == 'live-caller'
        yield SimpleNamespace(fds=(42, 43))
    monkeypatch.setattr(authority, 'RuntimeLock', lock)
    monkeypatch.setattr(capabilities, 'Capabilities', lambda state: SimpleNamespace(accept=accept))
    monkeypatch.setattr(capabilities, 'current', lambda: 'live-caller')
    class Process:
        returncode = 0
        def wait(self, **kwargs):
            events.append(('wait', kwargs))
            if timeout and kwargs:
                raise subprocess.TimeoutExpired('uv', 1)
        def terminate(self):
            events.append(('terminate', {}))
    def launch(argv, fd, **kwargs):
        assert fd == 41 and kwargs['extra_fds'] == (42, 43)
        assert kwargs['env']['UV_PYTHON_DOWNLOADS'] == 'never'
        assert kwargs['env']['PYTHONNOUSERSITE'] == '1'
        assert all(name not in kwargs['env'] for name in ('UV_INDEX_URL', 'UV_PROJECT_ENVIRONMENT', 'PYTHONPATH', 'AWS_SECRET_ACCESS_KEY', 'PIP_CONFIG_FILE'))
        assert root in Path(kwargs['env']['TMPDIR']).parents
        kwargs['stdout'].write('uv 0.12.21\n')
        kwargs['stdout'].flush()
        return Process()
    monkeypatch.setattr(authority, 'guarded_popen', launch)
    with instance.workspace() as workspace:
        if timeout:
            with pytest.raises(core.OverlayRefusal) as error:
                instance.command(['/usr/local/libexec/uv-pinned', '--version'], workspace, time.monotonic() + 120)
            assert error.value.status == 422
            assert [event[0] for event in events] == ['wait', 'terminate', 'wait']
        else:
            assert instance.command(['/usr/local/libexec/uv-pinned', '--version'], workspace, time.monotonic() + 120) == 'uv 0.12.21\n'
    assert list((root / '.staging').iterdir()) == []
