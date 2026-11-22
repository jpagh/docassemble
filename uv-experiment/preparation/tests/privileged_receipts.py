"""Test-only host bridge: real receipt IO as root, never a production import.

The host ubuntu user cannot mint trusted receipts. Only the two real admitted
SQL-timeout tests use this helper; their guardian and assertions remain ubuntu.
"""
import json
import os
from pathlib import Path
import sys

from sqlalchemy import create_engine, text

from docassemble.base.managed_publication import Publication
from docassemble.base.managed_requests import ManagedRequests
from docassemble_executor.request_continuation import write_timeout_receipt, consume_timeout_receipts

DISPOSABLE_URL = 'postgresql+psycopg2://postgres:preparation-test@127.0.0.1:55432/postgres'


def main():
    command, state_dir, url, payload = sys.argv[1:]
    if os.geteuid() != 0 or url != DISPOSABLE_URL:
        raise ValueError('only supplied disposable receipt test authority allowed')
    state = Path(state_dir)
    if not state.is_absolute() or not str(state).startswith('/tmp/pytest-of-'):
        raise ValueError('only pytest temporary receipt state allowed')
    engine = create_engine(url, connect_args={'options': '-csearch_path=preparation_test'})
    try:
        with engine.connect() as connection:
            if connection.scalar(text('SELECT current_schema()')) != 'preparation_test':
                raise ValueError('only preparation_test schema allowed')
        values = json.loads(payload)
        if command == 'write':
            singleton = Path(values['singleton'])
            if singleton.parent != state.parent / 'authority' or singleton.name != 'managed-request-continuation.lock':
                raise ValueError('only paired pytest guardian singleton allowed')
            result = write_timeout_receipt(state, singleton, values['captured'], values['exit_code'])
        elif command == 'consume':
            result = sorted(consume_timeout_receipts(ManagedRequests(Publication(engine, None, None, prefix='test_')), state))
        else:
            raise ValueError('unsupported test receipt command')
        print(json.dumps({'result': result, 'files': sorted(path.name for path in (state / 'request-timeouts').iterdir())}))
    finally:
        engine.dispose()


if __name__ == '__main__':
    main()
