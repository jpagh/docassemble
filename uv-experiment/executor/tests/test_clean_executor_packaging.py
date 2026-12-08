"""Actual frozen production wheel installation; fixture extension is not shipped."""
import json
import os
import shutil
import subprocess
import sys

from playground_overlay_fixture import ROOT


def test_clean_executor_frozen_noneditable_production_payload(tmp_path):
    environment = tmp_path / 'executor'
    binary = shutil.which(os.environ.get('UV_BINARY', 'uv'))
    assert subprocess.check_output([binary, '--version'], text=True).split()[:2] == ['uv', '0.12.21']
    env = dict(os.environ, UV_PROJECT_ENVIRONMENT=str(environment), UV_CACHE_DIR=str(tmp_path / 'cache'),
               UV_PYTHON=sys.executable, UV_PYTHON_DOWNLOADS='never')
    env.pop('VIRTUAL_ENV', None)
    env.pop('UV_PYTHON_PREFERENCE', None)
    command = [binary, 'sync', '--frozen', '--no-dev', '--no-editable', '--link-mode', 'copy',
               '--python', sys.executable, '--project', str(ROOT / 'uv-experiment/executor')]
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    script = '''import importlib.metadata as m, importlib.util, json, pathlib, sys, sysconfig
from docassemble_executor import cli, controller, uvsync
site = pathlib.Path(sysconfig.get_path('purelib'))
assert pathlib.Path(controller.__file__).is_relative_to(site)
assert pathlib.Path(sys.executable).resolve() == pathlib.Path(sys.argv[1]).resolve()
assert sys.version_info[:3] == (3,14,4)
names = {d.metadata['Name'].lower().replace('_','-') for d in m.distributions()}
assert not names & {'pytest','flask','alembic','gunicorn'}
for name in ('resumption_capture','resumption_authorization','resumption_sources','fixture_boot','fixture_sync','fixture_cli'):
    assert importlib.util.find_spec('docassemble_executor.'+name) is None
assert not list(site.glob('docassemble_executor/fixture*'))
assert not list(site.glob('docassemble_executor/resumption*'))
for args in (['init-db'], ['apply-runtime','--revision','r1','--fault-after-seconds','1']):
    try: cli.build_parser().parse_args(args)
    except SystemExit as refused: assert refused.code == 2
    else: raise AssertionError('fixture command accepted in clean CLI')
assert 'fault_after_seconds' not in __import__('inspect').signature(uvsync.sync_frozen).parameters
assert 'fault_after_seconds' not in __import__('inspect').signature(controller.apply_runtime).parameters
url = json.loads(m.distribution('docassemble-executor').read_text('direct_url.json'))
assert not url.get('dir_info',{}).get('editable',False)
print(json.dumps({'distributions':sorted(names),'controller':controller.__file__,'url':url},sort_keys=True))
'''
    result = subprocess.run([str(environment / 'bin/python'), '-I', '-B', '-c', script, sys.executable],
                            env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert 'docassemble-executor' in json.loads(result.stdout)['distributions']
