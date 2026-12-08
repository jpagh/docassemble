"""Deliberate interruption/source-build controls confined to the disposable fixture."""
from functools import partial

from . import controller, uvsync


def sync_frozen(bundle_dir, venv, uv_binary, cache_dir, log_dir=None,
                fault_after_seconds=None, env_extra=None, reinstall=False):
    def execute(bundle, environment, binary, cache, logs, extra, force, user=None):
        command = uvsync.build_sync_command(bundle, binary)
        if bundle_dir.name != 'runtime-fault' or fault_after_seconds is None:
            command.append('--no-build')
        if force:
            command.append('--reinstall')
        return uvsync._run_sync(bundle, environment, command, cache, logs, extra, user,
                               3600 if fault_after_seconds is None else fault_after_seconds)
    return uvsync._sync_bundle(bundle_dir, venv, uv_binary, cache_dir, log_dir,
                              env_extra, reinstall, execute)


def apply_runtime(paths, revision, fault_after_seconds):
    return controller._apply_runtime(paths, revision, bundle_name='runtime-fault',
        synchronize=partial(sync_frozen, fault_after_seconds=fault_after_seconds))
