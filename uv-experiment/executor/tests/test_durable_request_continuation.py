"""The executor delegates only a request id through the existing admission gate."""
import os
import pytest
from types import SimpleNamespace
from docassemble_executor.request_continuation import trusted_receipt_uids
from docassemble_executor import durable_work

pytestmark = pytest.mark.skipif(os.geteuid() not in trusted_receipt_uids(), reason="durable discovery requires root or da-environment state_dir authority")



def test_durable_continuation_launch_is_finite_admitted_and_request_scoped(monkeypatch, tmp_path):
    from docassemble.base import managed_requests
    from docassemble_executor import consumers
    paths = SimpleNamespace(state_dir=tmp_path, runtime_venv=tmp_path / 'locked-runtime', log_dir=tmp_path)
    monkeypatch.setattr(managed_requests, 'ManagedRequests', lambda _: SimpleNamespace(discover=lambda: ['request-id'], launch_binding=lambda _: {'id': 'request-id'}))
    calls = []
    monkeypatch.setattr(consumers, 'run_consumer', lambda *args, **kwargs: calls.append((args, kwargs)))
    durable_work.continue_requests(object(), paths)
    args, kwargs = calls[0]
    assert args[1] == [str(paths.runtime_venv / 'bin/python'), '-m',
        'docassemble.webapp.packages.managed_requests', '--once', '--request-id', 'request-id']
    assert kwargs['wait'] is False and kwargs['allow_nested'] is False and kwargs['launch'] is False
    assert kwargs['singleton'] == tmp_path / 'managed-request-continuation.lock'
    assert kwargs['singleton'].exists()
    assert (tmp_path / 'request-timeouts').stat().st_mode & 0o077 == 0


def test_durable_terminal_requests_never_launch(monkeypatch, tmp_path):
    from docassemble.base import managed_requests
    from docassemble_executor import consumers
    monkeypatch.setattr(managed_requests, 'ManagedRequests', lambda _: SimpleNamespace(discover=lambda: []))
    def forbidden(*args, **kwargs):
        raise AssertionError('terminal work must never be relaunched')
    monkeypatch.setattr(consumers, 'run_consumer', forbidden)
    durable_work.continue_requests(object(), SimpleNamespace(state_dir=tmp_path))


def test_timeout_pending_receipt_blocks_every_discovery_launch(monkeypatch, tmp_path):
    from docassemble.base import managed_requests
    from docassemble_executor import consumers, request_continuation
    paths = SimpleNamespace(state_dir=tmp_path, runtime_venv=tmp_path / 'locked-runtime', log_dir=tmp_path)
    monkeypatch.setattr(managed_requests, 'ManagedRequests', lambda _: SimpleNamespace(discover=lambda: ['request-id']))
    monkeypatch.setattr(request_continuation, 'consume_timeout_receipts', lambda *_: {'request-id'})
    def forbidden(*args, **kwargs):
        raise AssertionError('terminal pending reconciliation relaunched')
    monkeypatch.setattr(consumers, 'run_consumer', forbidden)
    durable_work.continue_requests(object(), paths)
