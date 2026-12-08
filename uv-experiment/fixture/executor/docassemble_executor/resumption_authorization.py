"""Exact supplemental authorization schema; stdlib only, not product authority.

The fixed byte inventory is not real-image attestation until baked execution and
actual image/module/interpreter origins are independently verified.
"""
import re
import uuid
from pathlib import Path

from .resumption_sources import SOURCE_PATHS
LOCAL_INPUTS = ('journal', 'applied', 'reported', 'installation_host')
AUTHORIZATION_FIELDS = {'format', 'binding', 'started_sha256', 'checkpoint_sha256', 'proof_sha256',
                        'nonce', 'image_id', 'producer_sources', 'preboot', 'local_inputs_sha256'}

def _hex(value, length=64):
    assert isinstance(value, str) and re.fullmatch('[0-9a-f]{' + str(length) + '}', value), 'invalid resumption digest/nonce'


def _positive(value):
    assert type(value) is int and value > 0, 'invalid resumption sequence'


def validate_boot_identity(boot):
    """Shape only; later trusted runner/producer must observe these kernel facts."""
    assert set(boot) == {'kernel_boot_id', 'pid_namespace', 'pid1_start_tick', 'executable', 'topology', 'pid', 'euid'}
    assert isinstance(boot['kernel_boot_id'], str) and str(uuid.UUID(boot['kernel_boot_id'])) == boot['kernel_boot_id']
    assert set(boot['pid_namespace']) == {'device', 'inode'}
    assert type(boot['pid_namespace']['device']) is int and boot['pid_namespace']['device'] >= 0
    _positive(boot['pid_namespace']['inode'])
    assert isinstance(boot['pid1_start_tick'], str) and re.fullmatch('[1-9][0-9]{0,19}', boot['pid1_start_tick'])
    executable = boot['executable']
    assert isinstance(executable, str) and len(executable) <= 4096
    assert executable.startswith('/') and str(Path(executable)) == executable and '..' not in Path(executable).parts
    assert boot['topology'] == 'root-pid1-executor' and type(boot['pid']) is int and boot['pid'] == 1
    assert type(boot['euid']) is int and boot['euid'] == 0


def validate_authorization(value, binding):
    assert set(value) == AUTHORIZATION_FIELDS and type(value['format']) is int and value['format'] == 1
    assert set(value['binding']) == {'run_id', 'container_id', 'source_sha256', 'zip_sha256'}
    _hex(value['binding']['run_id'], 32)
    for name in ('container_id', 'source_sha256', 'zip_sha256'):
        _hex(value['binding'][name])
    assert value['binding'] == binding
    for name in ('started_sha256', 'checkpoint_sha256', 'proof_sha256', 'nonce', 'image_id'):
        _hex(value[name])
    validate_boot_identity(value['preboot'])
    assert set(value['producer_sources']) == set(SOURCE_PATHS)
    for value_hash in value['producer_sources'].values():
        _hex(value_hash)
    _input_hashes(value['local_inputs_sha256'])


CREDENTIAL_LIFETIME_NS = 600_000_000_000
CREDENTIAL_FIELDS = {'format', 'binding', 'authorization_sha256', 'actor_id', 'api_key', 'issued_ns', 'expires_ns'}


def validate_terminal_credential(value, authorization, authorization_sha256, original, now):
    """Private transport data only; local use expiry is NOT API revocation.

    Slice4 must provision a fresh read_packages key for the original actor, with
    loopback IP constraints, then revoke it on success/failure before exporting
    evidence. Unlink this secret file and exclude it from failure directory copies.
    The container restart shares the host monotonic clock used by these bounds.
    """
    assert set(value) == CREDENTIAL_FIELDS and type(value['format']) is int and value['format'] == 1
    assert value['binding'] == authorization['binding']
    assert value['authorization_sha256'] == authorization_sha256
    # Original private publication is already bound to requester/approver/attempt
    # actor exactly 1 by captured authority policy, never a current public actor.
    assert value['actor_id'] == original['publication']['actor_id'] == '1'
    assert isinstance(value['api_key'], str) and re.fullmatch('[A-Za-z0-9]{32}', value['api_key'])
    # add_api_key uses random_alphanumeric(32); no arbitrary header data.
    issued, expires = value['issued_ns'], value['expires_ns']
    assert type(issued) is int and type(expires) is int
    assert 0 < issued <= now < expires and expires - issued <= CREDENTIAL_LIFETIME_NS


def _input_hashes(values):
    assert set(values) == set(LOCAL_INPUTS)
    for value in values.values():
        _hex(value)
