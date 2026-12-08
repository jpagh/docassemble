"""Build two explicit coherent shipped-core fixtures, not published releases."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from synthetic_release import repack_wheel, validate_version

from packaging.utils import canonicalize_name, parse_wheel_filename
from docassemble_executor.bundles import hash_project, verify_python_target
from docassemble_executor.paths import ExecutorPaths
from docassemble_executor.inventory import inspect_environment, inspect_material


def main():
    version = sys.argv[1]
    validate_version(version)
    root = Path('/usr/share/docassemble/managed/bundles')
    runtime = ExecutorPaths.from_env().runtime_venv
    # Validate every inherited pair before modifying any bundle or wheel.
    for bundle_name in ('core-r1', 'runtime-r1'):
        directory = root / bundle_name
        assert verify_python_target(directory / 'pyproject.toml', directory / 'uv.lock'), 'retained project and lock Python target mismatch'
    manifest = json.loads((root / 'manifest.json').read_text())
    source_identity = dict(manifest['identity'])
    source_versions = set(source_identity['core_versions'].values())
    assert len(source_versions) == 1, 'incoherent source core versions'
    core_version = source_versions.pop()
    provenance = {}
    for bundle_name in ('core-r1', 'runtime-r1'):
        directory = root / bundle_name
        project = (directory / 'pyproject.toml').read_text()
        for wheel in list((directory / 'wheels').glob('*.whl')):
            name, old, *_ = parse_wheel_filename(wheel.name)
            name = canonicalize_name(name)
            if name not in ('docassemble-base', 'docassemble-demo', 'docassemble-webapp', 'docassemble-sentinel-fixture'):
                continue
            overrides = {}
            if name == 'docassemble-base':
                for path in Path('/ticket/base').glob('managed*.py'):
                    overrides['docassemble/base/' + path.name] = path.read_bytes()
            if name == 'docassemble-webapp':
                for path in Path('/ticket/webapp').rglob('*.py'):
                    overrides['docassemble/webapp/' + path.relative_to('/ticket/webapp').as_posix()] = path.read_bytes()
            with tempfile.TemporaryDirectory(dir=directory) as staging:
                output, identity = repack_wheel(wheel, staging, version,
                    core_version=core_version, overrides=overrides)
                new_wheel = wheel.with_name(output.name)
                wheel.unlink()
                shutil.move(output, new_wheel)
            provenance[bundle_name + '/' + name] = identity
            output = new_wheel
            project = project.replace(wheel.name, output.name)
        (directory / 'pyproject.toml').write_text(project)
        (directory / 'uv.lock').unlink()
        subprocess.run(['uv', 'lock', '--offline', '--no-config', '--python', sys.executable], cwd=directory, check=True)
        assert verify_python_target(directory / 'pyproject.toml', directory / 'uv.lock'), 'retained project and lock Python target mismatch'
        subprocess.run(['uv', 'sync', '--frozen', '--offline', '--no-build', '--no-config', '--python', sys.executable], cwd=directory,
            env=dict(os.environ, UV_PROJECT_ENVIRONMENT=str(runtime)), check=True)
        (directory / 'inventory.json').write_text(json.dumps({'distributions': inspect_environment(runtime),
            'files': inspect_material(runtime)}, sort_keys=True))
    for name in ('core-r1', 'runtime-r1'):
        manifest['bundles'][name] = hash_project(root / name)
        manifest['inventories'][name] = json.loads((root / name / 'inventory.json').read_text())
    manifest['identity']['core_versions'] = {'docassemble.' + name: version for name in ('base', 'demo', 'webapp')}
    manifest['identity']['synthetic_release'] = {
        'fixture_only': True, 'not_a_published_registry_release': True,
        'version': version, 'source_identity': source_identity, 'wheels': provenance}
    manifest['executor_inventory'] = {'distributions': inspect_environment(Path('/usr/share/docassemble/executor-venv')),
        'files': inspect_material(Path('/usr/share/docassemble/executor-venv'))}
    (root / 'manifest.json').write_text(json.dumps(manifest, sort_keys=True, indent=2))
    subprocess.run(['chown', '-R', 'da-environment:da-environment', str(runtime)], check=True)
    # No descriptor is baked: the initial disposable fixture first boots normally;
    # each deployment explicitly provisions its own exact image descriptor.
    shutil.rmtree('/etc/docassemble/qualified-image', ignore_errors=True)


if __name__ == '__main__':
    main()
