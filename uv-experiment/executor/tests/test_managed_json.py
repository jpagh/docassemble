"""Proof response imports must work without the webapp or third-party packages."""
import ast
from pathlib import Path
import subprocess
import sys
import textwrap


ROOT = Path(__file__).resolve().parents[3]


def test_proof_response_payload_imports_with_only_stdlib_and_base(tmp_path):
    code = textwrap.dedent('''
        import importlib.util
        import json
        import sys
        from datetime import datetime, timedelta, timezone
        from types import MappingProxyType

        sys.path.extend(sys.argv[1:])
        assert importlib.util.find_spec('docassemble.webapp') is None
        import response_payload
        from docassemble.base.managed_json import json_response_payload
        assert response_payload.json_response_payload is json_response_payload
        assert json_response_payload.__module__ == 'docassemble.base.managed_json'
        stamp = datetime(2026, 10, 23, 8, 31, 47, 123456, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        nested = {'ready_at': stamp, 'expires_at': stamp + timedelta(seconds=300),
                  'other': [None, (stamp, True, 2, 'retained')]}
        typed = MappingProxyType({'request_publication_digest': nested})
        result = json.loads(json.dumps(response_payload.json_response_payload(typed)))
        assert result == {'request_publication_digest': {
            'ready_at': stamp.isoformat(), 'expires_at': (stamp + timedelta(seconds=300)).isoformat(),
            'other': [None, [stamp.isoformat(), True, 2, 'retained']]}}
        assert nested['ready_at'] is stamp and isinstance(nested['other'][1], tuple)
        assert not any(name == 'docassemble.base.managed' or
                       name.startswith(('sqlalchemy', 'packaging', 'flask', 'docassemble.webapp'))
                       for name in sys.modules)
        print('isolated stdlib/base proof serializer import: passed')
    ''')
    result = subprocess.run([sys.executable, '-I', '-S', '-c', code,
                             str(ROOT / 'docassemble_base'), str(ROOT / 'uv-experiment/preparation')],
                            cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'isolated stdlib/base proof serializer import: passed' in result.stdout


def test_managed_json_is_single_stdlib_implementation_and_normal_import():
    product = ast.parse((ROOT / 'docassemble_base/docassemble/base/managed_json.py').read_text())
    definitions = [node for node in ast.walk(product) if isinstance(node, ast.FunctionDef)]
    assert [node.name for node in definitions] == ['json_response_payload']
    imports = [node for node in ast.walk(product) if isinstance(node, (ast.Import, ast.ImportFrom))]
    for node in imports:
        modules = [node.module] if isinstance(node, ast.ImportFrom) else [alias.name for alias in node.names]
        assert all(module.split('.')[0] in sys.stdlib_module_names for module in modules)
    for path in (ROOT / 'uv-experiment/preparation/response_payload.py',
                 ROOT / 'docassemble_webapp/docassemble/webapp/packages/managed.py'):
        tree = ast.parse(path.read_text())
        assert any(isinstance(node, ast.ImportFrom) and node.module == 'docassemble.base.managed_json' and
                   any(alias.name == 'json_response_payload' for alias in node.names) for node in tree.body)
        assert not any(isinstance(node, ast.FunctionDef) and node.name == 'json_response_payload' for node in ast.walk(tree))
    proof = ast.parse((ROOT / 'uv-experiment/preparation/response_payload.py').read_text())
    assert len(proof.body) == 2 and isinstance(proof.body[0], ast.Expr) and isinstance(proof.body[1], ast.ImportFrom)
