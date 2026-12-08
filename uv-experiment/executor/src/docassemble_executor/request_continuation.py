"""Trusted timeout receipts; runtime exit codes never carry exception text.

Only the executor launcher writes state_dir, after acquiring the guardian's
singleton. Discovery consumes receipts; a SQL publication always wins. Reaping
runs on discovery, with 24-hour expired known receipts settled before removal.
Launcher death between runtime timeout exit and receipt fsync permits a bounded
fenced re-attempt (at most three claimed continuations, one publication).
Pre-claim connection tries are counted only by launcher restarts, mutate nothing
and allocate no installation attempt; guardian-specific exit evidence is deferred.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
import time
import uuid

from sqlalchemy import select

from docassemble.base.managed_preparation import PreparationError
from docassemble.base.managed_requests import TERMINAL, refusal

TIMEOUT_EXITS = {81: 'lock_timeout', 82: 'statement_timeout', 83: 'connect_timeout'}
MAX_AGE_SECONDS = 86400


def trusted_receipt_uids() -> set[int]:
    import pwd
    try:
        return {0, pwd.getpwnam('da-environment').pw_uid}
    except KeyError:
        return {0}


@contextmanager
def receipt_authority(state_dir: Path):
    """Writer identity -> trusted parent -> private child, with separate refusals."""
    owners = trusted_receipt_uids()
    if os.geteuid() not in owners:
        raise PreparationError('request timeout receipt writer invalid')
    parent = directory = None
    try:
        parent = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        info = os.fstat(parent)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in owners or info.st_mode & 0o022:
            raise PreparationError('request timeout receipt ownership invalid')
        try:
            os.mkdir('request-timeouts', mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
        try:
            directory = os.open('request-timeouts', os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        except OSError as error:
            raise PreparationError('request timeout receipt child invalid') from error
        child = os.fstat(directory)
        if child.st_uid not in owners or child.st_mode & 0o077:
            raise PreparationError('request timeout receipt child invalid')
        def unchanged():
            current = state_dir.lstat()
            current_child = os.stat('request-timeouts', dir_fd=parent, follow_symlinks=False)
            if (current.st_dev != info.st_dev or current.st_ino != info.st_ino or
                    not stat.S_ISDIR(current.st_mode) or current.st_uid not in owners or current.st_mode & 0o022):
                raise PreparationError('request timeout receipt ownership invalid')
            if (current_child.st_dev != child.st_dev or current_child.st_ino != child.st_ino or
                    not stat.S_ISDIR(current_child.st_mode) or current_child.st_uid not in owners or current_child.st_mode & 0o077):
                raise PreparationError('request timeout receipt child invalid')
        unchanged()
        yield directory, unchanged
    except OSError as error:
        raise PreparationError('request timeout receipt ownership invalid') from error
    finally:
        if directory is not None:
            os.close(directory)
        if parent is not None:
            os.close(parent)


def receipt_directory(state_dir: Path) -> Path:
    with receipt_authority(state_dir):
        return state_dir / 'request-timeouts'


def write_timeout_receipt(state_dir: Path, singleton: Path, captured: dict, exit_code: int) -> bool:
    if exit_code not in TIMEOUT_EXITS:
        return False
    with receipt_authority(state_dir) as (directory, unchanged):
        # A separate open description's nonblocking exclusive acquisition proves
        # no surviving guardian owns this singleton, and owns it THROUGH fsync.
        with singleton.open('r') as slot:
            try:
                fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return False
            target = str(uuid.UUID(captured['id'])) + '.json'
            if target in os.listdir(directory):
                return False  # Serialized launchers cannot overwrite prior history.
            record = {'request_id': captured['id'], 'captured_fence': captured['fence'],
                'result_digest': captured['result_digest'], 'exit_code': exit_code,
                'reason': TIMEOUT_EXITS[exit_code], 'timestamp': time.time(), 'singleton_held': True}
            temporary = '.' + uuid.uuid4().hex
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            promoted = complete = False
            try:
                created = os.fstat(fd)
                def identity(info):
                    return (info.st_dev, info.st_ino, info.st_uid, info.st_mode, info.st_nlink)
                if (not stat.S_ISREG(created.st_mode) or created.st_uid != os.geteuid() or
                        created.st_mode & 0o077 or created.st_nlink != 1):
                    raise PreparationError('request timeout receipt identity invalid')
                # Keep the original descriptor alive through final-name verification.
                # Never reopen a pathname to establish the inode we actually wrote.
                with os.fdopen(fd, 'w', closefd=False) as stream:
                    json.dump(record, stream, separators=(',', ':'))
                    stream.flush()
                    os.fsync(fd)
                unchanged()
                if (identity(os.fstat(fd)) != identity(created) or
                        identity(os.stat(temporary, dir_fd=directory, follow_symlinks=False)) != identity(created)):
                    raise PreparationError('request timeout receipt identity invalid')
                os.replace(temporary, target, src_dir_fd=directory, dst_dir_fd=directory)
                promoted = True
                os.fsync(directory)
                if (identity(os.fstat(fd)) != identity(created) or
                        identity(os.stat(target, dir_fd=directory, follow_symlinks=False)) != identity(created)):
                    raise PreparationError('request timeout receipt identity invalid')
                complete = True
            finally:
                os.close(fd)
                for name in ([target] if promoted and not complete else []) + [temporary]:
                    try:
                        os.unlink(name, dir_fd=directory)
                    except FileNotFoundError:
                        pass
                if not complete:
                    os.fsync(directory)
            return True


def consume_timeout_receipts(requests, state_dir: Path) -> set[str]:
    with receipt_authority(state_dir) as (directory, unchanged):
        return _consume_timeout_receipts(requests, directory, unchanged)


def _consume_timeout_receipts(requests, directory, unchanged) -> set[str]:
    pending = set()
    # Incomplete atomic writes are never authority. Reap crash-left temp files
    # only after 24h; regular receipts must settle SQL before age removal.
    for name in os.listdir(directory):
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if name.startswith('.') and stat.S_ISREG(info.st_mode) and time.time() - info.st_mtime > MAX_AGE_SECONDS:
            unchanged()
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)
    for name in os.listdir(directory):
        if not name.endswith('.json'):
            continue
        request_id = name[:-5]
        pending.add(request_id)
        try:
            unchanged()
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_uid not in trusted_receipt_uids() or info.st_mode & 0o077 or info.st_size > 1024:
                raise ValueError('invalid receipt')
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            with os.fdopen(fd) as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                    raise ValueError('invalid receipt')
                record = json.load(stream)
            if (set(record) != {'request_id', 'captured_fence', 'result_digest', 'exit_code', 'reason', 'timestamp', 'singleton_held'} or
                    record['request_id'] != str(uuid.UUID(request_id)) or record['singleton_held'] is not True or
                    record['exit_code'] not in TIMEOUT_EXITS or TIMEOUT_EXITS[record['exit_code']] != record['reason'] or
                    not isinstance(record['timestamp'], (int, float)) or record['timestamp'] > time.time() + 60):
                raise ValueError('invalid receipt')
            unchanged()
            with requests.service.engine.begin() as connection:
                # Bounds are local to the receipt observer transaction too; a
                # long-held SQL row keeps its receipt, not a relaunched consumer.
                connection.exec_driver_sql('SET LOCAL lock_timeout = 10000')
                connection.exec_driver_sql('SET LOCAL statement_timeout = 30000')
                environment = requests.service._environment(connection)
                unchanged()
                row = connection.execute(select(requests.table).where(
                    requests.table.c.id == request_id).with_for_update()).mappings().first()
                if row is None:
                    print('request timeout receipt discarded: unknown request', flush=True)
                else:
                    row = dict(row)
                    candidate = requests.service._candidate(connection, row['candidate_id'])
                    if row['state'] in TERMINAL:
                        print('request timeout receipt discarded: terminal request', flush=True)
                    elif (row['fence'] not in (record['captured_fence'], record['captured_fence'] + 1) or
                            (row['result_digest'] or candidate['result_digest']) != record['result_digest']):
                        print('request timeout receipt discarded: stale binding', flush=True)
                    else:
                        requests.reconcile(connection, environment, row)
                        if row['attempt_id'] or row['state'] in TERMINAL:
                            print('request timeout receipt discarded: SQL publication or terminal wins', flush=True)
                        else:
                            requests._write(connection, row, state='failed', failure=refusal(record['reason']))
                            print('request timeout receipt reconciled' + (' after expiry' if time.time() - record['timestamp'] > MAX_AGE_SECONDS else ''), flush=True)
            unchanged()
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)
            pending.discard(request_id)
        except (ValueError, TypeError, KeyError):
            print('request timeout receipt discarded: invalid record', flush=True)
            unchanged()
            os.unlink(name, dir_fd=directory)
            os.fsync(directory)
            pending.discard(request_id)
        except PreparationError:
            raise
        except Exception:
            # SQL unavailable/locked: receipt continues to fence launch. Never
            # age-delete a known failure before its SQL settlement is durable.
            pass
    return pending
