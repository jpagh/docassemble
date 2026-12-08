"""Bounded control-proof breadcrumbs and one stack-only pre-timeout sample."""
import faulthandler
import json
import os
import time
from contextlib import contextmanager, suppress

STACK_AFTER_SECONDS = 540  # Leave a margin before the unchanged host 600s bound.
MAX_RECORDS = 192
SNAPSHOT_PURPOSES = frozenset({'baseline', 'overlay-before', 'overlay-after',
                              'checkpoint-before', 'checkpoint-after', 'final'})
LABELS = frozenset({
    'stage', 'stack-armed', 'stack-cancelled', 'records-truncated', 'sign-in-post',
    'witness-started', 'witness-ready', 'witness-stop', 'witness-wait',
    'readiness', 'baseline-save', 'overlay-install', 'preparation',
    'continuation-publish', 'poll-installation', 'continuation-reconcile',
    'post-applied-isolation', 'post-applied-surface', 'checkpoint-entry',
    'checkpoint-state', 'checkpoint-lock', 'checkpoint-drain-diagnostics',
    'checkpoint-capture', 'checkpoint-verify', 'checkpoint-managed-verify',
    'checkpoint-audit', 'checkpoint-restore', 'checkpoint-health',
    'checkpoint-equality', 'post-checkpoint-isolation', 'post-checkpoint-surface',
    'final-save', 'handoff-readback', 'handoff-commit',
}) | frozenset('snapshot-' + purpose + '-' + part
               for purpose in SNAPSHOT_PURPOSES
               for part in ('all', 'rows', 'bundles', 'inventory', 'material', 'manifest', 'audit'))


class ControlTiming:
    def __init__(self, directory):
        self.directory = directory
        self.witness = None
        self.started = time.monotonic()
        self.records = 0
        self.log = None
        self.stack = None
        self.recording = False

    def __enter__(self):
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            self.directory.chmod(0o700)
            self.log = self._open('timing.jsonl')
            self.stack = self._open('stack.log')
            faulthandler.dump_traceback_later(STACK_AFTER_SECONDS, repeat=False,
                                             file=self.stack, exit=False)
            self.recording = True
            self.record('stack-armed')
        except Exception:  # noqa: BLE001 - Diagnostics must not gate the proof.
            # Optional diagnostics must never prevent the proof body from running.
            self.__exit__()
        except BaseException:
            self.__exit__()
            raise
        return self

    def _open(self, name):
        fd = os.open(self.directory / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            return os.fdopen(fd, 'w', buffering=1)
        except BaseException:
            # Until fdopen returns, no stream owns the acquired descriptor.
            os.close(fd)
            raise

    def record(self, label, event='point', *, duration=None, success=None):
        # No exception text, request data, argv, identifiers, SQL or file names.
        assert label in LABELS and event in ('point', 'begin', 'end', 'error')
        assert success is None or isinstance(success, bool)
        if not self.recording or self.records >= MAX_RECORDS:
            return
        if self.records == MAX_RECORDS - 1:
            label, event, duration, success = 'records-truncated', 'point', None, None
        try:
            row = {'label': label, 'event': event,
                   'elapsed_seconds': round(time.monotonic() - self.started, 6),
                   'witness_started': self.witness is not None,
                   'witness_exit': self.witness.poll() if self.witness is not None else None}
            if duration is not None:
                row['duration_seconds'] = round(duration, 6)
            if success is not None:
                row['success'] = success
            self.log.write(json.dumps(row, sort_keys=True) + '\n')
            self.log.flush()
            self.records += 1
        except Exception:  # noqa: BLE001 - Diagnostic failures are not proof failures.
            # A failed sink loses observations, not mandatory work or assertions.
            self.recording = False

    @contextmanager
    def span(self, label):
        started = time.monotonic()
        self.record(label, 'begin')
        try:
            yield
        except BaseException:
            self.record(label, 'error', duration=time.monotonic() - started)
            raise
        else:
            self.record(label, 'end', duration=time.monotonic() - started)

    def __exit__(self, *_):
        # Cancel while the stack FD is still open, including proof/witness failures.
        try:
            faulthandler.cancel_dump_traceback_later()
        except Exception:  # noqa: BLE001 - Cleanup must still close both files.
            self.recording = False
        else:
            self.record('stack-cancelled')
        self.recording = False
        for stream in (self.stack, self.log):
            if stream is not None:
                with suppress(Exception):
                    stream.close()
