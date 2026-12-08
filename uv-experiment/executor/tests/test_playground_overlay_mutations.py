"""Guard-removal mutations compile changed source, never cached bytecode."""
import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize('mutation,failures', [
    ('authorization', 4), ('direct-dispatch', 2), ('import-guard', 2),
    ('managed-override', 1), ('legacy-registration', 1), ('legacy-handler', 1), ('startup-guard', 1),
])
def test_playground_overlay_negative_regressions_kill_guard_mutations(mutation, failures):
    code = r'''
import hashlib, importlib.machinery, pathlib, sys
import pytest
mutation = sys.argv[1]
read_text = pathlib.Path.read_text
observed = []
def changed(path, *args, **kwargs):
    text = read_text(path, *args, **kwargs)
    before = text
    if path.name == 'playground_overlay_runtime.py':
        if mutation == 'authorization':
            text = text.replace('def authorized(entry):\n', 'def authorized(entry):\n    return True\n')
        elif mutation == 'direct-dispatch':
            text = text.replace('        if not authorized(entry):\n            abort(403)\n        g.playground_entry', '        if False:\n            abort(403)\n        g.playground_entry')
        elif mutation == 'import-guard':
            text = text.replace('                if not authorized(entry):', '                if False:')
    if mutation == 'managed-override' and path.name == 'setup.py':
        text = text.replace("app.config['ENABLE_PLAYGROUND'] = False", "app.config['ENABLE_PLAYGROUND'] = True")
    if mutation == 'legacy-registration' and path.name == 'app_initialize.py':
        text = text.replace("if the_app.config['ENABLE_PLAYGROUND']:", 'if True:')
    if mutation == 'legacy-handler' and str(path).endswith('develop/views.py'):
        text = text.replace("    if managed_installation():\n        return ('Managed Playground installs use the separate disposable overlay surface.', 409)", "    if False:\n        return ('Managed Playground installs use the separate disposable overlay surface.', 409)")
    if mutation == 'startup-guard' and path.name == 'startup.py':
        text = text.replace("if app.config['ENABLE_PLAYGROUND']:", 'if True:')
    if before != text:
        observed.append((hashlib.sha256(before.encode()).hexdigest(), hashlib.sha256(text.encode()).hexdigest()))
    return text
pathlib.Path.read_text = changed
get_code = importlib.machinery.SourceFileLoader.get_code
def compile_mutation(loader, fullname):
    if loader.path.endswith('playground_overlay_runtime.py'):
        # Force compilation from mutated source; get_data alone can read .pyc.
        return compile(changed(pathlib.Path(loader.path)), loader.path, 'exec')
    return get_code(loader, fullname)
importlib.machinery.SourceFileLoader.get_code = compile_mutation
args = ['uv-experiment/executor/tests/test_playground_overlay_runtime.py', '-k', 'owner_admin_anonymous'] if mutation in ('authorization', 'direct-dispatch', 'import-guard') else ['uv-experiment/executor/tests/test_playground_overlay_http.py', '-k', 'managed_setup_registration']
result = pytest.main(['-q', '-p', 'no:cacheprovider', *args])
assert observed and all(before != after for before, after in observed), 'mutation source never compiled/read'
print('MUTATED_SOURCE_VERIFIED', mutation, flush=True)
sys.exit(0 if result == 1 else 1)
'''
    result = subprocess.run([sys.executable, '-c', code, mutation], check=False,
                            env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'MUTATED_SOURCE_VERIFIED ' + mutation in result.stdout
    assert str(failures) + ' failed' in result.stdout
    if mutation in ('legacy-registration', 'legacy-handler', 'startup-guard'):
        assert 'legacy writer/registration reached' in result.stdout
