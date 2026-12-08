"""Image-build tooling pins, verified downloads and the offline overlay contract."""
import hashlib
import os
import re
import subprocess
import zipfile
from pathlib import Path

import pytest
from playground_overlay_fixture import ROOT, adapter

FIXTURE = ROOT / 'uv-experiment/fixture'
MANIFEST = FIXTURE / 'playground-tooling-wheels.txt'


def pinned_wheels():
    return [line.split() for line in MANIFEST.read_text().splitlines() if line and not line.startswith('#')]


def test_playground_tooling_wheels_manifest_agrees_with_overlay():
    core = adapter()
    rows = pinned_wheels()
    assert len(rows) == len(core.PINS) == 3
    assert {filename for filename, _, _ in rows} == {
        f'{name}-{version}-py3-none-any.whl' for name, version in core.PINS.items()
    }
    for _, digest, url in rows:
        assert re.fullmatch(r'[a-f0-9]{64}', digest)
        assert url.startswith('https://files.pythonhosted.org/packages/') and url.endswith('/')
    script = (FIXTURE / 'image-build.sh').read_text()
    assert 'done < "$FIXTURE/playground-tooling-wheels.txt"' in script
    assert str(core.TOOLING) in script
    assert not any(version in script for version in core.PINS.values())
    assert 'find "$BUNDLE_ROOT" -name' not in script
    assert 'chown -R root:root /usr/share/docassemble/playground-tooling' in script
    assert 'install -d -m 700 -o www-data -g www-data /var/lib/docassemble/playground-site' in script


def test_playground_tooling_wheels_satisfy_sanitized_build_requirement(tmp_path):
    import tomllib
    core = adapter()
    source = tmp_path / 'source.zip'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('project/pyproject.toml',
            '[build-system]\nrequires=["setuptools"]\nbuild-backend="setuptools.build_meta"\n'
            '[project]\nname="docassemble.Example"\nversion="1.0"\n')
        archive.writestr('project/docassemble/Example/__init__.py', '')
    project = tmp_path / 'project'
    core.sanitize_source(source, project)
    config = tomllib.loads((project / 'pyproject.toml').read_text())
    assert config['build-system']['requires'] == ['setuptools==' + core.PINS['setuptools']]
    assert config['build-system']['build-backend'] == 'setuptools.build_meta'


def download_block(tmp_path):
    script = (FIXTURE / 'image-build.sh').read_text()
    block = script.split('PLAYGROUND_TOOLING=', 1)[1].split('\nchown -R root:root', 1)[0]
    return 'set -euo pipefail\nPLAYGROUND_TOOLING=' + block.replace(
        '/usr/share/docassemble/playground-tooling/wheels', str(tmp_path / 'tooling'))


def build_tooling(tmp_path, *, fault=None, failing_wheel=None):
    fixtures = tmp_path / 'downloads'
    fixtures.mkdir()
    manifest = tmp_path / MANIFEST.name
    rows = []
    for filename, _, url in pinned_wheels():
        name, version, _ = filename.split('-', 2)
        info = f'{name}-{version}.dist-info/'
        with zipfile.ZipFile(fixtures / filename, 'w') as archive:
            archive.writestr(info + 'METADATA', f'Metadata-Version: 2.2\nName: {name}\nVersion: {version}\n')
            archive.writestr(info + 'WHEEL', 'Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n')
            archive.writestr(info + 'RECORD', '')
        digest = hashlib.sha256((fixtures / filename).read_bytes()).hexdigest()
        if fault == 'hash' and filename == failing_wheel:
            digest = '0' * 64
        rows.append(f'{filename} {digest} {url}\n')
    # Synthetic bytes/hashes exercise the actual shell loop without network.
    # The separate manifest test binds its filenames/versions to the real pins.
    manifest.write_text('# test artifacts\n\n' + ''.join(rows))
    tools = tmp_path / 'bin'
    tools.mkdir()
    curl = tools / 'curl'
    curl.write_text('''#!/bin/bash
set -eu
printf '%s\\n' "$*" >> "$DOWNLOAD_TRACE"
while [ "$#" -gt 0 ]; do
    if [ "$1" = --output ]; then output=$2; shift; fi
    url=$1
    shift
done
wheel=${url##*/}
if [ "$wheel" = "$FAILING_WHEEL" ]; then
    case "$DOWNLOAD_FAULT" in
        download) echo 'simulated HTTP 404' >&2; exit 22 ;;
        missing) rm -f "$output"; exit 0 ;;
        empty) : > "$output"; exit 0 ;;
    esac
fi
cp "$WHEEL_FIXTURES/$wheel" "$output"
''')
    curl.chmod(0o755)
    result = subprocess.run(['bash', '-c', download_block(tmp_path)], check=False, capture_output=True, text=True,
        env=dict(os.environ, PATH=str(tools) + ':' + os.environ['PATH'], FIXTURE=str(tmp_path),
                 WHEEL_FIXTURES=str(fixtures), DOWNLOAD_TRACE=str(tmp_path / 'trace'),
                 FAILING_WHEEL=failing_wheel or '', DOWNLOAD_FAULT=fault or ''))
    return result, tmp_path / 'tooling'


def test_playground_tooling_wheels_verified_downloads_satisfy_runtime_tooling(tmp_path, monkeypatch):
    result, tooling = build_tooling(tmp_path)
    assert result.returncode == 0, result.stderr
    assert tooling.stat().st_mode & 0o777 == 0o755
    assert {path.name for path in tooling.iterdir()} == {row[0] for row in pinned_wheels()}
    core = adapter()
    monkeypatch.setattr(core, 'TOOLING', tooling)
    # The native suite is also run unprivileged. Simulate the image's subsequent
    # root:root chown, leaving the real wheel permissions/metadata checks intact.
    original_stat = Path.stat
    def root_owned(path, *args, **kwargs):
        info = original_stat(path, *args, **kwargs)
        if path.parent == tooling and path.suffix == '.whl':
            fields = list(info)
            fields[4:6] = [0, 0]
            return os.stat_result(fields)
        return info
    monkeypatch.setattr(Path, 'stat', root_owned)
    found = core.Overlay.tooling(object())
    assert {Path(path).name for path in found} == {row[0] for row in pinned_wheels()}
    for filename, digest, _ in (line.split() for line in (tmp_path / MANIFEST.name).read_text().splitlines()
                                if line and not line.startswith('#')):
        path = tooling / filename
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        assert path.stat().st_mode & 0o777 == 0o644
    trace = (tmp_path / 'trace').read_text().splitlines()
    assert len(trace) == 3
    for command, (filename, _, url) in zip(trace, pinned_wheels(), strict=True):
        assert '--fail --silent --show-error --location --retry 3' in command
        assert '--proto =https --proto-redir =https' in command
        assert command.endswith(url + filename)


@pytest.mark.parametrize('filename', [row[0] for row in pinned_wheels()])
@pytest.mark.parametrize('fault,message', [
    ('download', 'Playground tooling download failed'),
    ('missing', 'required Playground tooling wheel missing or empty'),
    ('empty', 'required Playground tooling wheel missing or empty'),
    ('hash', 'Playground tooling SHA256 mismatch'),
])
def test_playground_tooling_wheels_fail_specifically_without_retaining_bad_download(tmp_path, filename, fault, message):
    result, tooling = build_tooling(tmp_path, fault=fault, failing_wheel=filename)
    assert result.returncode != 0
    assert f'{message}: {filename}' in result.stderr
    assert not (tooling / filename).exists()
    assert not list(tooling.glob('.download.*'))
