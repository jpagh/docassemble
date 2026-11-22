"""Source-loaded real scratch adapter fixtures (no full develop imports)."""
import importlib.util
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
WEB = ROOT / 'docassemble_webapp/docassemble/webapp'


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def wheel(path, *, name='docassemble.Example', version='1.0', module='Example', dependency='missing-playground-dependency==1', broken=False, extra=None):
    distribution = name.replace('.', '_').replace('-', '_')
    if path.is_dir():
        path = path / f'{distribution}-{version}-py3-none-any.whl'
    info = distribution + '-' + version + '.dist-info/'
    files = {f'docassemble/{module}/__init__.py': b'raise RuntimeError("broken scratch")\n' if broken else b'__version__ = "1.0"\n',
             f'docassemble/{module}/data/questions/test.yml': b'---\nmandatory: true\nquestion: Scratch works\n',
             f'docassemble/{module}/data/static/test.txt': b'scratch resource',
             info + 'METADATA': f'Metadata-Version: 2.2\nName: {name}\nVersion: {version}\nRequires-Dist: {dependency}\n'.encode(),
             info + 'WHEEL': b'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n',
             info + 'RECORD': b''}
    files.update(extra or {})
    with zipfile.ZipFile(path, 'w') as archive:
        for filename, data in files.items():
            archive.writestr(filename, data)
    return path


def adapter():
    return load('playground_test_adapter', WEB / 'packages/playground_overlay.py')
