"""Synthetic fixture wheel identities must not borrow published release versions."""
import base64
import csv
import hashlib
import importlib.util
import io
from pathlib import Path
import zipfile

from packaging.requirements import Requirement
from packaging.version import Version
import pytest


FIXTURE = Path(__file__).resolve().parents[2] / 'fixture'


def module():
    spec = importlib.util.spec_from_file_location('synthetic_release', FIXTURE / 'synthetic_release.py')
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def wheel(directory, version='1.10.14', requirement='docassemble.base==1.10.14'):
    path = directory / f'docassemble_webapp-{version}-py3-none-any.whl'
    with zipfile.ZipFile(path, 'w') as archive:
        prefix = f'docassemble_webapp-{version}.dist-info/'
        archive.writestr(prefix + 'METADATA', f'Metadata-Version: 2.3\nName: docassemble.webapp\nVersion: {version}\nRequires-Dist: {requirement}\nRequires-Dist: docassemble.demo=={version}\nRequires-Dist: Mako==1.4.2\n\nDescription remains 1.10.14\n')
        archive.writestr(prefix + 'WHEEL', 'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
        archive.writestr(prefix + 'RECORD', '')
        archive.writestr('docassemble/webapp/__init__.py', '__version__ = "1.10.14"\n')
    return path


def test_synthetic_release_repack_coherent_metadata_record_and_provenance(tmp_path):
    release = module()
    original = wheel(tmp_path)
    target = tmp_path / 'output'
    target.mkdir()
    output, provenance = release.repack_wheel(original, target, release.UPGRADE, core_version='1.10.14', declare_server=True)
    assert output.name == 'docassemble_webapp-1.10.14+uvreal.2-py3-none-any.whl'
    assert provenance['fixture_only'] is True
    assert provenance['not_a_published_registry_release'] is True
    assert provenance['source_version'] == '1.10.14'
    assert provenance['input_sha256'] == hashlib.sha256(original.read_bytes()).hexdigest()
    assert provenance['output_sha256'] == hashlib.sha256(output.read_bytes()).hexdigest()
    with zipfile.ZipFile(output) as archive:
        metadata = archive.read('docassemble_webapp-1.10.14+uvreal.2.dist-info/METADATA').decode()
        assert 'Version: 1.10.14+uvreal.2\n' in metadata
        requirements = [Requirement(line.removeprefix('Requires-Dist: ')) for line in metadata.splitlines() if line.startswith('Requires-Dist: ')]
        assert {str(r) for r in requirements} == {'docassemble.base==1.10.14+uvreal.2', 'docassemble.demo==1.10.14+uvreal.2', 'Mako==1.4.2', 'gunicorn==23.0.0'}
        assert metadata.endswith('Description remains 1.10.14\n')
        record = 'docassemble_webapp-1.10.14+uvreal.2.dist-info/RECORD'
        rows = list(csv.reader(io.StringIO(archive.read(record).decode())))
        assert {row[0] for row in rows} == set(archive.namelist())
        for path, digest, size in rows:
            if path == record:
                assert digest == size == ''
            else:
                data = archive.read(path)
                assert digest == 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=')
                assert int(size) == len(data)
    assert Version('1.10.14') < Version(release.OLDER_IMAGE) < Version(release.UPGRADE) < Version(release.FAULT) < Version(release.NEWER_IMAGE)


@pytest.mark.parametrize('requirement', ['docassemble.base>=1.10.14', 'docassemble.base==1.10.13', 'docassemble.base @ https://example.invalid/base.whl'])
def test_synthetic_release_repack_refuses_incoherent_input(tmp_path, requirement):
    release = module()
    source = wheel(tmp_path, requirement=requirement)
    with pytest.raises(ValueError, match='coherent exact core dependency'):
        release.repack_wheel(source, tmp_path, release.UPGRADE, core_version='1.10.14')


@pytest.mark.parametrize('version', ['1.10.15', '1.10.14+uvreal.02', '1.10.14+other.2'])
def test_synthetic_release_repack_refuses_published_or_noncanonical_identity(tmp_path, version):
    release = module()
    with pytest.raises(ValueError, match='synthetic release identity'):
        release.repack_wheel(wheel(tmp_path), tmp_path, version, core_version='1.10.14')


@pytest.mark.parametrize('source_version', ['1.10.14', '1.10.14+uvreal.1'])
@pytest.mark.parametrize('version', ['1.10.14+uvreal.1', '1.10.14+uvreal.2', '1.10.14+uvreal.3', '1.10.14+uvreal.4'])
def test_synthetic_release_real_pinned_uv_solve_and_frozen_sync(tmp_path, version, source_version):
    import json
    import os
    import shutil
    import subprocess
    import sys

    release = module()
    binary = shutil.which(os.environ.get('UV_BINARY', 'uv'))
    assert binary is not None
    assert subprocess.check_output([binary, '--version'], text=True).split()[:2] == ['uv', '0.12.21']
    assert sys.version_info[:3] == (3, 14, 4)
    inputs, outputs = tmp_path / 'inputs', tmp_path / 'wheels'
    inputs.mkdir()
    outputs.mkdir()
    for name, dependencies in [('docassemble_base', []), ('docassemble_demo', ['docassemble.base']),
                               ('docassemble_webapp', ['docassemble.base', 'docassemble.demo']),
                               ('docassemble_sentinel_fixture', ['docassemble.base'])]:
        old = '1.0.0' if name.endswith('fixture') else source_version
        source = inputs / f'{name}-{old}-py3-none-any.whl'
        prefix = f'{name}-{old}.dist-info/'
        metadata = f'Metadata-Version: 2.3\nName: {name}\nVersion: {old}\n'
        metadata += ''.join(f'Requires-Dist: {dep}=={source_version}\n' for dep in dependencies) + '\n'
        with zipfile.ZipFile(source, 'w') as archive:
            archive.writestr(prefix + 'METADATA', metadata)
            archive.writestr(prefix + 'WHEEL', 'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
            archive.writestr(prefix + 'RECORD', '')
        release.repack_wheel(source, outputs, version, core_version=source_version)
    project = tmp_path / 'pyproject.toml'
    project.write_text('[project]\nname="synthetic-fixture-solve"\nversion="0"\nrequires-python="==3.14.*"\ndependencies=["docassemble-base==' + version + '","docassemble-demo==' + version + '","docassemble-webapp==' + version + '","docassemble-sentinel-fixture==1.0.0"]\n[tool.uv]\npackage=false\n[tool.uv.sources]\n' + ''.join(f'{name.replace("_", "-")}={{path="wheels/{path.name}"}}\n' for path in sorted(outputs.glob('*.whl')) for name in [path.name.split('-')[0]]))
    environment = dict(os.environ, UV_PYTHON=sys.executable, UV_PYTHON_DOWNLOADS='never',
                       UV_PROJECT_ENVIRONMENT=str(tmp_path / 'runtime'), UV_CACHE_DIR=str(tmp_path / 'cache'))
    command = [binary, 'lock', '--offline', '--no-config', '--python', sys.executable, '--project', str(tmp_path)]
    solved = subprocess.run(command, env=environment, capture_output=True, text=True)
    assert solved.returncode == 0, solved.stderr
    lock = (tmp_path / 'uv.lock').read_bytes()
    synced = subprocess.run([binary, 'sync', '--frozen', '--no-build', '--offline', '--no-config', '--python', sys.executable, '--project', str(tmp_path)], env=environment, capture_output=True, text=True)
    assert synced.returncode == 0, synced.stderr
    assert (tmp_path / 'uv.lock').read_bytes() == lock
    inventory = json.loads(subprocess.check_output([str(tmp_path / 'runtime/bin/python'), '-c', 'import importlib.metadata as m,json; print(json.dumps({m.metadata(n)["Name"]:m.version(n) for n in ["docassemble-base","docassemble-demo","docassemble-webapp","docassemble-sentinel-fixture"]}))'], text=True))
    assert inventory == {'docassemble_base': version, 'docassemble_demo': version,
                         'docassemble_webapp': version, 'docassemble_sentinel_fixture': '1.0.0'}


def test_synthetic_release_repack_refuses_core_filename_outside_original_baseline(tmp_path):
    release = module()
    source = wheel(tmp_path, version='1.0.0')
    with pytest.raises(ValueError, match='unexpected synthetic wheel source identity'):
        release.repack_wheel(source, tmp_path, release.UPGRADE, core_version='1.10.14')
