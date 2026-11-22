"""Real private descriptor IO at the single-use Playground stage boundary."""
import json
import os

import pytest
from playground_overlay_fixture import ROOT


@pytest.fixture
def helper(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / 'uv-experiment/preparation'))
    import playground_control_handoff
    return playground_control_handoff


@pytest.fixture
def root():
    if os.geteuid() != 0:
        pytest.skip('actual root-owned proof IO requires native root run')


def binding():
    return {'run_id': 'a' * 32, 'container_id': 'b' * 64, 'source_sha256': 'c' * 64, 'zip_sha256': 'd' * 64}


def complete(helper, base):
    authority = {name: 'e' * 64 if name.endswith('_sha256') else {} for name in helper.AUTHORITY_FIELDS}
    authority['original_zip_sha256'] = binding()['zip_sha256']
    authority['applied'] = {name: 'original' for name in ('request_id', 'candidate_id', 'result_digest', 'attempt_id', 'revision_id')}
    proof = {'authority': authority, 'overlay_catalog': {'docassemble-qualified26': {'slot': 'a' * 32, 'owner': '1',
        'project': 'default', 'name': 'docassemble-qualified26', 'import_name': 'docassemble.Qualified26'}}}
    with helper.ControlHandoff(binding(), 'control', base) as handoff:
        handoff.complete(proof, {'exit': 0, 'sha256': 'e' * 64})
    return proof


def test_control_handoff_actual_roundtrip_immutable_single_use_and_chain(helper, root, tmp_path):
    base = tmp_path / 'private'
    proof = complete(helper, base)
    installed = (base / binding()['run_id'] / 'installed.json').read_bytes()
    for stage in ('control-checkpoint', 'control-restart'):
        with helper.ControlHandoff(binding(), stage, base) as handoff:
            assert handoff.previous['proof'] == proof
            handoff.complete(proof, {'exit': 0, 'sha256': 'f' * 64})
        assert (base / binding()['run_id'] / 'installed.json').read_bytes() == installed
        with pytest.raises(FileExistsError), helper.ControlHandoff(binding(), stage, base):
            pytest.fail('duplicate consumer reached its body')
    assert base.stat().st_mode & 0o777 == 0o700
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in (base / binding()['run_id']).iterdir())
    with pytest.raises(FileExistsError), helper.ControlHandoff(binding(), 'control', base):
        pytest.fail('duplicate installing stage')


@pytest.mark.parametrize('field', ['run_id', 'container_id', 'source_sha256', 'zip_sha256'])
def test_control_handoff_foreign_identity_is_not_successor_authority(helper, root, tmp_path, field):
    base = tmp_path / 'private'
    complete(helper, base)
    foreign = dict(binding(), **{field: 'f' * len(binding()[field])})
    with pytest.raises((AssertionError, FileNotFoundError)), helper.ControlHandoff(foreign, 'control-checkpoint', base):
        pytest.fail('foreign identity admitted')


@pytest.mark.parametrize('mutation', ['missing', 'truncated', 'oversized', 'predecessor', 'unknown-field', 'duplicate-field', 'proof-rebase'])
def test_control_handoff_changed_predecessor_fails_closed(helper, root, tmp_path, mutation):
    base = tmp_path / 'private'
    proof = complete(helper, base)
    path = base / binding()['run_id'] / 'installed.json'
    if mutation == 'missing':
        path.unlink()
    elif mutation == 'truncated':
        path.write_bytes(b'{')
    elif mutation == 'oversized':
        path.write_bytes(b' ' * (helper.MAX_BYTES + 1))
    elif mutation == 'duplicate-field':
        path.write_bytes(path.read_bytes()[:-1] + b',"format":1}')
    elif mutation == 'proof-rebase':
        with helper.ControlHandoff(binding(), 'control-checkpoint', base) as handoff:
            proof['authority']['applied']['request_id'] = 'foreign'
            with pytest.raises(AssertionError):
                handoff.complete(proof, {'exit': 0, 'sha256': 'e' * 64})
        assert not (path.parent / 'checkpoint-complete.json').exists()
        return
    else:
        value = json.loads(path.read_bytes())
        value['predecessor_sha256' if mutation == 'predecessor' else 'unknown'] = 'f' * 64
        path.write_bytes(helper.canonical(value))
    with pytest.raises((AssertionError, FileNotFoundError, ValueError)), helper.ControlHandoff(binding(), 'control-checkpoint', base):
        pytest.fail('changed predecessor admitted')
    assert not (path.parent / 'checkpoint.started').exists()


def test_control_handoff_incomplete_consumer_cannot_resume(helper, root, tmp_path):
    base = tmp_path / 'private'
    complete(helper, base)
    with pytest.raises(RuntimeError), helper.ControlHandoff(binding(), 'control-checkpoint', base):
        raise RuntimeError('bounded stage failed')
    with pytest.raises(FileExistsError), helper.ControlHandoff(binding(), 'control-checkpoint', base):
        pytest.fail('incomplete invocation resumed')
    with pytest.raises(FileNotFoundError), helper.ControlHandoff(binding(), 'control-restart', base):
        pytest.fail('missing checkpoint completion admitted')


@pytest.mark.parametrize('mutation', ['symlink', 'hardlink', 'mode', 'owner', 'directory', 'base-symlink', 'base-mode', 'run-symlink'])
def test_control_handoff_untrusted_real_files_are_never_repaired(helper, root, tmp_path, mutation):
    base = tmp_path / 'private'
    complete(helper, base)
    path = base / binding()['run_id'] / 'installed.json'
    if mutation == 'symlink':
        copied = tmp_path / 'copied'
        copied.write_bytes(path.read_bytes())
        copied.chmod(0o600)
        path.unlink()
        path.symlink_to(copied)
    elif mutation == 'hardlink':
        os.link(path, tmp_path / 'linked')
    elif mutation == 'mode':
        path.chmod(0o644)
    elif mutation == 'owner':
        os.chown(path, 33, 33)
    elif mutation == 'directory':
        path.unlink()
        path.mkdir(mode=0o600)
    elif mutation == 'base-mode':
        base.chmod(0o755)
    else:
        directory = base if mutation == 'base-symlink' else path.parent
        moved = tmp_path / 'moved'
        directory.rename(moved)
        directory.symlink_to(moved, target_is_directory=True)
    with pytest.raises((AssertionError, OSError)), helper.ControlHandoff(binding(), 'control-checkpoint', base):
        pytest.fail('untrusted file admitted')
    if mutation == 'mode':
        assert path.stat().st_mode & 0o777 == 0o644
    if mutation == 'owner':
        assert path.stat().st_uid == 33


def test_control_handoff_detects_directory_replacement_after_open(helper, root, tmp_path):
    base = tmp_path / 'private'
    proof = complete(helper, base)
    with helper.ControlHandoff(binding(), 'control-checkpoint', base) as handoff:
        directory = base / binding()['run_id']
        directory.rename(tmp_path / 'old')
        directory.mkdir(mode=0o700)
        with pytest.raises(AssertionError, match='replaced'):
            handoff.complete(proof, {'exit': 0, 'sha256': 'e' * 64})
    assert not (directory / 'checkpoint-complete.json').exists()


def test_control_handoff_detects_file_replacement_during_descriptor_read(helper, root, tmp_path, monkeypatch):
    path = tmp_path / 'record'
    path.write_bytes(b'original')
    path.chmod(0o600)
    read = os.read
    replaced = False
    def replace(fd, length):
        nonlocal replaced
        raw = read(fd, length)
        if not replaced:
            replaced = True
            path.rename(tmp_path / 'old')
            path.write_bytes(b'foreign')
            path.chmod(0o600)
        return raw
    monkeypatch.setattr(helper.os, 'read', replace)
    with pytest.raises(AssertionError, match='replaced'):
        helper.private_read(path)


def test_control_handoff_requires_actual_root_not_mocked_owner(helper, tmp_path):
    if os.geteuid() == 0:
        pytest.skip('non-root refusal exercised by ubuntu native suite')
    with pytest.raises(AssertionError, match='requires root'), helper.ControlHandoff(binding(), 'control', tmp_path / 'private'):
        pytest.fail('non-root admitted')


def test_control_handoff_successor_cannot_mutate_loaded_expectations_in_place(helper, root, tmp_path):
    base = tmp_path / 'private'
    complete(helper, base)
    with helper.ControlHandoff(binding(), 'control-checkpoint', base) as handoff:
        proof = handoff.previous['proof']
        proof['authority']['applied']['request_id'] = 'rebased'
        with pytest.raises(AssertionError, match='rebased'):
            handoff.complete(proof, {'exit': 0, 'sha256': 'e' * 64})
    assert not (base / binding()['run_id'] / 'checkpoint-complete.json').exists()


def test_control_handoff_changed_start_during_body_prevents_completion(helper, root, tmp_path):
    base = tmp_path / 'private'
    proof = complete(helper, base)
    with helper.ControlHandoff(binding(), 'control-checkpoint', base) as handoff:
        started = base / binding()['run_id'] / 'checkpoint.started'
        started.write_bytes(b'{}')
        with pytest.raises(AssertionError, match='start changed'):
            handoff.complete(proof, {'exit': 0, 'sha256': 'e' * 64})
    assert not (started.parent / 'checkpoint-complete.json').exists()


@pytest.mark.parametrize('mutation', ['audit-in-place', 'hosts-in-place', 'audit-copy', 'hosts-copy',
                                       'start', 'predecessor', 'predecessor-witness'])
def test_control_handoff_restart_never_rebases_audit_or_hosts_and_pins_chain(helper, root, tmp_path, mutation):
    from copy import deepcopy
    base = tmp_path / 'private'
    proof = complete(helper, base)
    with helper.ControlHandoff(binding(), 'control-checkpoint', base) as handoff:
        handoff.complete(proof, {'exit': 0, 'sha256': 'f' * 64})
    directory = base / binding()['run_id']
    installed = (directory / 'installed.json').read_bytes()
    checkpoint = (directory / 'checkpoint-complete.json').read_bytes()
    with helper.ControlHandoff(binding(), 'control-restart', base) as handoff:
        candidate = handoff.previous['proof'] if mutation.endswith('in-place') else deepcopy(proof)
        if mutation.startswith('audit'):
            candidate['authority']['managed_audit_sha256'] = 'a' * 64
        elif mutation.startswith('hosts'):
            candidate['authority']['hosts'] = [{'id': 'new-claim-host', 'generation': 2}]
        elif mutation == 'start':
            (directory / 'restart.started').write_bytes(b'{}')
        else:
            changed = json.loads(checkpoint)
            if mutation == 'predecessor':
                changed['predecessor_sha256'] = 'a' * 64
            else:
                changed['witness']['sha256'] = 'a' * 64
            (directory / 'checkpoint-complete.json').write_bytes(helper.canonical(changed))
        with pytest.raises(AssertionError):
            handoff.complete(candidate, {'exit': 0, 'sha256': 'e' * 64})
    assert (directory / 'installed.json').read_bytes() == installed
    if mutation not in ('predecessor', 'predecessor-witness'):
        assert (directory / 'checkpoint-complete.json').read_bytes() == checkpoint
    assert not (directory / 'resumption-complete.json').exists()
    with pytest.raises((AssertionError, FileExistsError)), helper.ControlHandoff(binding(), 'control-restart', base):
        pytest.fail('failed single-use restart was reused')
