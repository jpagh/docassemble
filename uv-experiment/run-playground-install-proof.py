#!/usr/bin/env python3
"""Separate normal scratch, qualified managed-control and published-fence proofs.

Native orchestration tests double Docker. Real image/container execution requires
separate authorization.
Preserves the 600 second command bound and existing protected-resource exclusions.
"""
import hashlib
import json
import os
import re
import subprocess
import time
import tarfile
import uuid
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / 'preparation'))
from playground_control_handoff import source_sha256, canonical, source_inventory, producer_source_manifest, read_source_bytes

# Fixed stdlib protocol, source-bound with the fresh chain; never a pyc/import
# fallback or product dependency on the host.
import types
DIAGNOSTICS = types.ModuleType('host_fixed_diagnostics')
_diagnostic_path = Path(__file__).resolve().parent / 'preparation/playground_control_diagnostics.py'
exec(compile(read_source_bytes(_diagnostic_path), str(_diagnostic_path), 'exec', dont_inherit=True), DIAGNOSTICS.__dict__)

INVENTORY = source_inventory(Path(__file__).resolve().parent / 'preparation')
CODE = INVENTORY.CODE

from proof_resources import cleanup, refuse_existing

ROOT = Path(__file__).resolve().parents[1]
PYTHON = INVENTORY.PYTHON
SCRIPT = '/repo/uv-experiment/preparation/playground_install_proof.py'
FENCE_DETAIL = 'published DB intent reconciled; runtime restart/apply/recovery remains fenced'
NAMES = ('da-26-playground-disabled', 'da-26-playground-unconfigured',
         'da-26-playground-unsafe', 'da-26-playground-normal',
         'da-26-playground-control', 'da-26-playground-fence')

# Like checkpoint_restore_proof, provision real complete-backup YAML only in the
# disposable control. Do this before qualification/intent/snapshots, never inside
# capture or by passing enabled inputs over disabled application configuration.
CONTROL_BACKUP_CONFIGURATION = '''import os
from pathlib import Path
import yaml
from docassemble_executor.config import load_config
from docassemble_executor.checkpoints import require_complete_backup
from docassemble_executor.paths import ExecutorPaths
assert not Path(os.environ['DA_QUALIFIED_IMAGE_BASELINE']).exists(), 'backup configuration required before image qualification'
paths = ExecutorPaths.from_env()
config = load_config(paths.config_file)
config.update({'backup days': 14, 'backup file storage': True, 'read only file system': False})
config['db']['backup'] = True
require_complete_backup({}, config)
paths.config_file.write_text(yaml.safe_dump(config))
require_complete_backup({}, load_config(paths.config_file))
print('PASS explicit complete local backup configuration before control image qualification')
'''


def status_summary(status):
    """HTTP-decoded status only; keep fixed enums/booleans, not arbitrary detail."""
    values = {'mode': {'normal', 'maintenance', 'recovery'},
              'reconciliation': {'observed-maintenance', 'resumed-normal', 'resumed-recovery', 'legacy-adoption'},
              'detail': {FENCE_DETAIL, 'independent boot validation in progress'}}
    summary = {key: value if isinstance(value := status.get(key), str) and value in allowed else '[redacted]'
               for key, allowed in values.items()}
    for key in ('normal_ready', 'local_receipt_bound'):
        value = status.get(key)
        summary[key] = value if isinstance(value, bool) else None
    return summary


def read_boot_status(run, name, timeout):
    result = run(['docker', 'exec', name, 'curl', '-fsS', '--max-time', '5',
                  'http://127.0.0.1/status.json'], check=False, timeout=timeout)
    if result.returncode:
        return {}
    try:
        status = json.loads(result.stdout)
    except (ValueError, TypeError):
        return {}
    return status if isinstance(status, dict) else {}


def capture_boot_diagnostics(run, evidence, name, label, status):
    """Keep the supervisor's logs/ps/wchan and add anonymous status readback."""
    if not status:
        try:
            status = read_boot_status(run, name, 15)
        except (OSError, subprocess.TimeoutExpired):
            status = {}
    summary = status_summary(status)
    (evidence / (label + '-status.json')).write_text(json.dumps(summary, indent=2, sort_keys=True))
    commands = {
        'container': ['docker', 'logs', '--tail', '400', name],
        'procs': ['docker', 'exec', name, 'ps', '-eo', 'pid,ppid,stat,etime,args'],
        'wchan': ['docker', 'exec', name, 'sh', '-c',
                  'for p in /proc/[0-9]*; do echo "$p $(cat $p/comm 2>/dev/null) $(cat $p/wchan 2>/dev/null)"; done'],
    }
    for kind, argv in commands.items():
        try:
            result = run(argv, check=False, timeout=15)
            output = result.stdout + result.stderr
        except (OSError, subprocess.TimeoutExpired):
            output = 'bounded diagnostic command unavailable or timed out\n'
        (evidence / (label + '-' + kind + '.log')).write_text(safe_diagnostic(output))
    return summary


def wait_for_boot(run, evidence, name, label, *, expected='normal', timeout=600):
    """Bound the whole readiness wait, including stalled exec/curl commands."""
    deadline = time.monotonic() + timeout
    status = {}
    while time.monotonic() < deadline:
        try:
            status = read_boot_status(run, name, min(15, max(0.001, deadline - time.monotonic())))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            ready = run(['docker', 'exec', name, 'curl', '-sS', '--max-time', '5', '-o', '/dev/null',
                         '-w', '%{http_code}', 'http://127.0.0.1/health_check?ready=1'],
                        check=False, timeout=min(15, remaining))
            if expected == 'normal':
                satisfied = (status.get('mode') == 'normal' and status.get('normal_ready') is True
                             and ready.returncode == 0 and ready.stdout == '200')
            else:
                satisfied = (status.get('mode') == 'maintenance' and status.get('normal_ready') is False
                             and status.get('reconciliation') == 'observed-maintenance'
                             and status.get('local_receipt_bound') is False and status.get('detail') == FENCE_DETAIL
                             and ready.returncode == 0 and ready.stdout == '400')
            if satisfied:
                (evidence / (label + '-status.json')).write_text(json.dumps(status_summary(status), indent=2, sort_keys=True))
                return status
        except subprocess.TimeoutExpired:
            pass
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(2, remaining))
    summary = capture_boot_diagnostics(run, evidence, name, label, status)
    raise RuntimeError(label + ' boot did not reach ' + expected + ' within the bounded wait: ' + json.dumps(summary, sort_keys=True))


def copy_control_zip(run, evidence, source, target):
    """Transfer only generated upload bytes, never overlay slots or catalog."""
    archive = evidence / 'Scratch26.zip'
    run(['docker', 'cp', source + ':/tmp/playground-overlay-proof/Scratch26.zip', str(archive)])
    original = hashlib.sha256(archive.read_bytes()).hexdigest()
    run(['docker', 'exec', target, 'mkdir', '-p', '/tmp/playground-overlay-proof'])
    run(['docker', 'cp', str(archive), target + ':/tmp/playground-overlay-proof/Scratch26.zip'])
    observed = run(['docker', 'exec', target, 'sha256sum', '/tmp/playground-overlay-proof/Scratch26.zip']).stdout.split()
    assert observed and observed[0] == original, 'independent control received different ZIP bytes'
    (evidence / 'control-transfer.json').write_text(json.dumps({
        'source_container': source, 'target_container': target, 'sha256': original,
        'copied_files': ['Scratch26.zip'], 'no_overlay_state_copied': True}, indent=2))
    return original


def safe_diagnostic(value):
    """Defense in depth: ephemeral API keys are exactly 32 ASCII alphanumerics."""
    return re.sub(r'(?<![A-Za-z0-9])[A-Za-z0-9]{32}(?![A-Za-z0-9])', '[redacted-key-shaped-token]', value)


def copy_private_control(run, evidence, name, destination):
    """Never export credential escrow, even when cleanup previously succeeded."""
    import io
    import tarfile
    result = run(['docker', 'exec', name, 'tar', '-C', '/tmp/playground-control-proof',
                  '--exclude=terminal-credential.json', '--exclude=.terminal-credential-escrow',
                  '--exclude=terminal-credential-context.json', '--exclude=.terminal-credential-context',
                  '--exclude=.terminal-credential-context-*',
                  '-cf', '-', '.'], check=False, timeout=15, binary=True)
    assert result.returncode == 0 and isinstance(result.stdout, bytes), 'private evidence archive unavailable'
    with tarfile.open(fileobj=io.BytesIO(result.stdout)) as archive:
        for member in archive.getmembers():
            path = Path(member.name)
            assert not path.is_absolute() and '..' not in path.parts and 'terminal-credential' not in path.name
            assert member.isdir() or member.isfile(), 'private archive link refused'
        destination.mkdir(mode=0o700, exist_ok=True)
        destination.chmod(0o700)
        archive.extractall(destination, filter='data')
    for path in destination.rglob('*'):
        path.chmod(0o700 if path.is_dir() else 0o600)


def preserve_failed_stage(run, evidence, name, kind, *, private_safe=True):
    # Preserve the root-owned witness independently, before slower readbacks and
    # regardless of whether copying the large proof tree succeeds.
    witness = evidence / (kind + '-failed-root-witness')
    copies = {}
    for label, source, target in (
            ('root-witness', '/tmp/playground-root-witness/.', witness),
            ('control-private', '/tmp/playground-control-proof/.', evidence / (kind + '-failed-control-private')),
            ('proof', '/tmp/playground-overlay-proof/.', evidence / (kind + '-failed'))):
        if not private_safe:
            copies[label] = {'outcome': 'blocked-credential-cleanup', 'exit': None}
            continue
        try:
            if label == 'control-private':
                copy_private_control(run, evidence, name, target)
                copies[label] = {'outcome': 'returned', 'exit': 0}
                continue
            if label in ('root-witness', 'control-private'):
                target.mkdir(mode=0o700, exist_ok=True)
                target.chmod(0o700)
            copied = run(['docker', 'cp', name + ':' + source, str(target)], check=False, timeout=15)
            copies[label] = {'outcome': 'returned', 'exit': copied.returncode}
            if label == 'proof':
                (evidence / (kind + '-failed-copy.log')).write_text(safe_diagnostic(copied.stdout + copied.stderr))
        except subprocess.TimeoutExpired:
            copies[label] = {'outcome': 'timeout', 'exit': None}
            if label == 'proof':
                (evidence / (kind + '-failed-copy.log')).write_text('bounded evidence copy timed out\n')
        except (OSError, AssertionError, ValueError, tarfile.TarError):
            copies[label] = {'outcome': 'unavailable', 'exit': None}
            if label == 'proof':
                (evidence / (kind + '-failed-copy.log')).write_text('bounded evidence copy unavailable\n')
    # Copy status contains no arbitrary command output; real rows stay untouched.
    status = evidence / (kind + '-failed-copy.json')
    status.write_text(json.dumps(copies, indent=2, sort_keys=True))
    status.chmod(0o600)
    if witness.exists():
        witness.chmod(0o700)
    capture_boot_diagnostics(run, evidence, name, kind + '-failed', {})


def inspect_control(run, name, binding, image_id=None):
    rows = json.loads(run(['docker', 'inspect', name]).stdout)
    assert isinstance(rows, list) and len(rows) == 1
    row = rows[0]
    assert row['Id'] == name == binding['container_id'], 'exact control container changed'
    assert row['Name'] == '/' + NAMES[4], 'exclusive runner container name changed'
    policy = row['HostConfig']['RestartPolicy']
    assert set(policy) == {'Name', 'MaximumRetryCount'} and policy['Name'] == 'no', 'automatic restart policy enabled'
    assert type(policy['MaximumRetryCount']) is int and policy['MaximumRetryCount'] == 0, 'automatic retry policy enabled'
    assert row['RestartCount'] == 0 and type(row['RestartCount']) is int, 'automatic restart observed'
    assert row['State']['Running'] is True and type(row['State']['Pid']) is int and row['State']['Pid'] > 0
    assert isinstance(row['State']['StartedAt'], str) and 0 < len(row['State']['StartedAt']) <= 128, 'invalid container start identity'
    image = row['Image']
    assert re.fullmatch('sha256:[0-9a-f]{64}', image), 'missing immutable image identity'
    if image_id is not None: assert image == image_id, 'control image changed'
    return {'container_id': row['Id'], 'image_id': image, 'host_pid': row['State']['Pid'], 'started_at': row['State']['StartedAt']}


def validate_runner_boot(value):
    """Strict bounded transport shape; fixed image helper interprets actual /proc."""
    assert isinstance(value, dict) and set(value) == {'kernel_boot_id', 'pid_namespace', 'pid1_start_tick', 'executable', 'topology', 'pid', 'euid'}
    assert isinstance(value['kernel_boot_id'], str) and str(uuid.UUID(value['kernel_boot_id'])) == value['kernel_boot_id']
    namespace = value['pid_namespace']
    assert isinstance(namespace, dict) and set(namespace) == {'device', 'inode'}
    assert type(namespace['device']) is int and namespace['device'] >= 0
    assert type(namespace['inode']) is int and namespace['inode'] > 0
    assert isinstance(value['pid1_start_tick'], str) and re.fullmatch('[1-9][0-9]{0,19}', value['pid1_start_tick'])
    path = value['executable']
    assert isinstance(path, str) and 0 < len(path) <= 4096 and Path(path).is_absolute() and '..' not in Path(path).parts and str(Path(path)) == path
    assert value['topology'] == 'root-pid1-executor' and type(value['pid']) is int and value['pid'] == 1
    assert type(value['euid']) is int and value['euid'] == 0


def fixed_operation(run, name, binding, action, *, timeout=600, diagnostic_sink=None, **data):
    payload = {'action': action, 'binding': binding, **data}
    def retain(diagnostic):
        if diagnostic_sink is not None:
            try:
                diagnostic_sink(diagnostic)
            except Exception:
                pass  # Best effort only; refusal and cleanup remain unchanged.
    try:
        result = run(['docker', 'exec', '-i', name, PYTHON, '-I', '-B', str(CODE / 'playground_control_runner.py')],
                     check=False, timeout=timeout, input=canonical(payload).decode())
    except (OSError, subprocess.TimeoutExpired):
        retain(DIAGNOSTICS.unavailable(action))
        raise
    if result.returncode:
        # Never forward raw subprocess streams, even to a diagnostic sink.
        retain(DIAGNOSTICS.parse(result.stdout, action))
        raise RuntimeError('fixed control ' + action + ' refused')
    assert len(result.stdout) <= 2 * 1024 * 1024
    value = json.loads(result.stdout)
    assert isinstance(value, dict) and canonical(value).decode() == result.stdout
    fields = {'inspect': {'boot', 'producer_sources', 'python'}, 'arm': {'boot', 'nonce', 'authorization_sha256'},
              'event': {'boot', 'image_id', 'binding', 'nonce', 'authorization_sha256', 'event_sha256'},
              'provision': {'provisioned'}, 'revoke': {'revoked', 'unlinked', 'credential_created'}}
    if action == 'event' and set(value) == {'pending'}:
        assert value['pending'] is True
        return value
    assert set(value) == fields[action], 'malformed fixed runner response'
    if 'boot' in value: validate_runner_boot(value['boot'])
    for field in ('nonce', 'authorization_sha256', 'image_id', 'event_sha256'):
        if field in value: assert isinstance(value[field], str) and re.fullmatch('[0-9a-f]{64}', value[field])
    if 'binding' in value: assert value['binding'] == binding and set(value['binding']) == set(binding)
    if action == 'inspect':
        assert value['python'] == PYTHON
        assert isinstance(value['producer_sources'], dict) and set(value['producer_sources']) == set(INVENTORY.SOURCE_PATHS)
        assert all(isinstance(digest, str) and re.fullmatch('[0-9a-f]{64}', digest) for digest in value['producer_sources'].values())
    if action in ('provision', 'revoke'):
        assert all(type(flag) is bool for flag in value.values())
        assert value.get('provisioned', True) is True and value.get('revoked', True) is True and value.get('unlinked', True) is True
    return value


def preflight_diagnostic(raw):
    """Retain bounded traceback locations and reviewed literal assertions only."""
    import ast
    messages = set()
    for filename in ('playground_control_restart.py', 'playground_control_authority.py',
                     'playground_control_resumption.py', 'playground_control_handoff.py',
                     'playground_control_collector.py', 'playground_control_audit.py'):
        tree = ast.parse((ROOT / 'uv-experiment/preparation' / filename).read_text())
        messages.update(node.msg.value for node in ast.walk(tree) if isinstance(node, ast.Assert)
                        and isinstance(node.msg, ast.Constant) and isinstance(node.msg.value, str))
    lines = []
    for line in raw[-65536:].splitlines():
        frame = re.fullmatch(r'\s*File "([^"\n]+)", line ([0-9]+), in ([A-Za-z0-9_<>]+)', line)
        if frame and frame[1].startswith('/repo/uv-experiment/preparation/'):
            lines.append('File ' + Path(frame[1]).name + ':' + frame[2] + ' in ' + frame[3])
            continue
        error = re.fullmatch(r'(AssertionError|RuntimeError|ValueError|TypeError|KeyError|FileNotFoundError|PermissionError|ModuleNotFoundError|ImportError|TimeoutError)(?:: (.*))?', line)
        if error:
            message = error[2] if error[2] in messages else '[redacted]'
            lines.append(error[1] + ': ' + message)
    return '\n'.join(lines[-32:]) or '[redacted non-traceback output]'


def restart_control(run, evidence, control, binding, image):
    """Exactly one explicit restart of the same container and immutable image."""
    try:
        image_rows = json.loads(run(['docker', 'image', 'inspect', image]).stdout)
        assert len(image_rows) == 1
        before = inspect_control(run, control, binding, image_rows[0]['Id'])
        preflight = run(['docker', 'exec', '-i', control, PYTHON, '/repo/uv-experiment/preparation/playground_control_restart.py', 'preflight'],
                        input=canonical({'binding': binding, 'incarnation': before}).decode(), timeout=600, check=False)
        if preflight.returncode:
            diagnostic = {'stage': 'control-preflight', 'exit': preflight.returncode,
                          'stdout': preflight_diagnostic(preflight.stdout), 'stderr': preflight_diagnostic(preflight.stderr)}
            (evidence / 'control-preflight-failure.json').write_text(json.dumps(diagnostic, indent=2, sort_keys=True))
            raise RuntimeError('control-preflight stage refused')
        assert inspect_control(run, control, binding, before['image_id']) == before, 'control restarted during preflight'
        run(['docker', 'restart', control], timeout=600)
        wait_for_boot(run, evidence, control, 'control-restart', timeout=600)
        after = inspect_control(run, control, binding, before['image_id'])
        assert after['container_id'] == before['container_id'] and after['image_id'] == before['image_id']
        assert after['started_at'] != before['started_at'] and after['host_pid'] != before['host_pid'], 'control incarnation did not change'
        (evidence / 'control-restart-binding.json').write_text(json.dumps({
            'before': before, 'after': after, 'exclusive_runner': True,
            'explicit_restarts': 1, 'retry_restart': False}, indent=2, sort_keys=True))
        return after
    except (AssertionError, OSError, RuntimeError, subprocess.TimeoutExpired):
        preserve_failed_stage(run, evidence, control, 'control-restart')
        raise


def main():
    evidence = Path(os.environ['PROOF_EVIDENCE_DIR'])
    evidence.mkdir(parents=True, exist_ok=True)
    image = os.environ.get('PROOF_IMAGE', 'da-uv-24:local')
    commands = []
    def run(argv, check=True, timeout=600, *, input=None, binary=False):
        try:
            result = subprocess.run(argv, check=False, capture_output=True, text=not binary, timeout=timeout, input=input)
        except subprocess.TimeoutExpired:
            commands.append({'command': argv, 'exit': None, 'timeout': timeout})
            (evidence / 'commands.json').write_text(json.dumps(commands, indent=2))
            raise
        commands.append({'command': argv, 'exit': result.returncode})
        (evidence / 'commands.json').write_text(json.dumps(commands, indent=2))
        if check and result.returncode:
            raise RuntimeError('bounded proof command failed')
        return result
    def launch(name, settings):
        launched = run(['docker', 'run', '-d', '--restart=no', '--cap-add', 'SYS_PTRACE', '--security-opt', 'seccomp=unconfined', '--name', name,
             '-v', str(ROOT) + ':/repo:ro', '-e', 'DA_ADMIN_EMAIL=admin@example.com', '-e', 'DA_ADMIN_PASSWORD=FixtureAdmin101!',
             *[argument for setting in settings for argument in ('-e', setting)], image])
        wait_for_boot(run, evidence, name, name.removeprefix('da-26-playground-') + '-initial')
        return launched.stdout.strip()
    def stage(name, kind, binding=None):
        try:
            options = []
            if binding is not None:
                observed = run(['docker', 'inspect', '--format', '{{.Id}}', NAMES[4]]).stdout.strip()
                assert observed == binding['container_id'] == name, 'control container identity changed'
                options = [argument for field, value in binding.items() for argument in ('--control-' + field.replace('_', '-'), value)]
            result = run(['docker', 'exec', name, PYTHON, SCRIPT, *options, kind], check=False, timeout=600)
        except subprocess.TimeoutExpired as error:
            # TimeoutExpired may carry bytes even when subprocess uses text=True.
            output = ''.join(part.decode(errors='replace') if isinstance(part, bytes) else part or ''
                             for part in (error.stdout, error.stderr))
            (evidence / (kind + '.log')).write_text(safe_diagnostic(output))
            preserve_failed_stage(run, evidence, name, kind)
            raise
        except (AssertionError, OSError, RuntimeError):
            preserve_failed_stage(run, evidence, name, kind)
            raise
        (evidence / (kind + '.log')).write_text(safe_diagnostic(result.stdout + result.stderr))
        if result.returncode:
            preserve_failed_stage(run, evidence, name, kind)
            raise RuntimeError(name + ' stage=' + kind + ': command refused')
    refuse_existing(run, containers=NAMES)
    (evidence / 'image.json').write_text(run(['docker', 'image', 'inspect', image]).stdout)
    try:
        for name, enabled, site, kind in (
                (NAMES[0], None, '/var/lib/docassemble/playground-site', 'disabled'),
                (NAMES[1], 'true', '', 'unconfigured'),
                (NAMES[2], 'true', '/usr/share/docassemble/managed-runtime3.14', 'unsafe'),
                (NAMES[3], 'true', '/var/lib/docassemble/playground-site', 'install')):
            settings = ['DA_PLAYGROUND_SITE=' + site]
            if enabled is not None:
                settings.append('DA_PLAYGROUND_OVERLAY_ENABLED=' + enabled)
            launch(name, settings)  # Scratch stays unqualified across restart.
            stage(name, kind)
            if kind == 'install':
                run(['docker', 'restart', name])
                wait_for_boot(run, evidence, name, 'normal')
                stage(name, 'restart')
            run(['docker', 'cp', name + ':/tmp/playground-overlay-proof/.', str(evidence / kind)])
            (evidence / (kind + '-container.log')).write_text(safe_diagnostic(run(['docker', 'logs', name]).stdout))

        # Reproduce the old apparent hang from its real configuration, not markers.
        qualification = 'DA_QUALIFIED_IMAGE_BASELINE=/etc/docassemble/qualified-image/baseline.json'
        fence = NAMES[5]
        launch(fence, [qualification])  # Deliberately no durable work store.
        run(['docker', 'exec', fence, PYTHON, '/repo/uv-experiment/preparation/image_bridge_proof.py', 'setup'])
        stage(fence, 'qualified-disabled')
        run(['docker', 'restart', fence])
        wait_for_boot(run, evidence, fence, 'fence', expected='maintenance')
        stage(fence, 'fence')
        capture_boot_diagnostics(run, evidence, fence, 'fence', {})
        run(['docker', 'cp', fence + ':/tmp/playground-overlay-proof/.', str(evidence / 'fence')])

        # Deterministic HTTP control occurs on initial normal boot, before the
        # durable programs (autostart=false) are admitted after published restart.
        control = NAMES[4]
        container_id = launch(control, [qualification, 'DA_DURABLE_WORK_STORE=/var/lib/docassemble-build/qualified-retained',
                                       'DA_PLAYGROUND_OVERLAY_ENABLED=true', 'DA_PLAYGROUND_SITE=/var/lib/docassemble/playground-site'])
        assert re.fullmatch('[0-9a-f]{64}', container_id), 'control launch returned no exact container ID'
        control = container_id
        run(['docker', 'exec', control, PYTHON, '-c', CONTROL_BACKUP_CONFIGURATION], timeout=600)
        run(['docker', 'exec', control, PYTHON, '/repo/uv-experiment/preparation/image_bridge_proof.py', 'setup'])
        original = copy_control_zip(run, evidence, NAMES[3], control)
        binding = {'run_id': uuid.uuid4().hex, 'zip_sha256': original, 'container_id': container_id,
                   'source_sha256': source_sha256(ROOT / 'uv-experiment/preparation')}
        stage(control, 'control', binding)
        stage(control, 'control-checkpoint', binding)
        incarnation = restart_control(run, evidence, control, binding, image)
        stage(control, 'control-restart', binding)
        try:
            assert inspect_control(run, control, binding, incarnation['image_id']) == incarnation, 'final control incarnation changed'
            destination = evidence / 'control-root-witness'
            destination.mkdir(mode=0o700)
            run(['docker', 'cp', control + ':/tmp/playground-root-witness/.', str(destination)])
            copy_private_control(run, evidence, control, evidence / 'control-private')
            run(['docker', 'cp', control + ':/tmp/playground-overlay-proof/.', str(evidence / 'control')])
        except (OSError, RuntimeError, subprocess.TimeoutExpired):
            preserve_failed_stage(run, evidence, control, 'control-evidence')
            raise
        (evidence / 'control-container.log').write_text(safe_diagnostic(run(['docker', 'logs', control]).stdout))
        print('PASS scratch restart, published maintenance fence, and qualified overlay/exact-ZIP coexistence with receipt-driven resumption')
    finally:
        cleanup(run, containers=NAMES)


if __name__ == '__main__':
    main()
