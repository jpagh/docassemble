#!/usr/bin/env python3
"""Verify a fresh clean/fixture image using only exact owned disposable resources."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import uuid


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--image', required=True)
    parser.add_argument('--profile', choices=['clean', 'fixture'], required=True)
    parser.add_argument('--evidence', required=True)
    args = parser.parse_args()
    out = Path(args.evidence)
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    name = 'uv-real-02-construction-' + uuid.uuid4().hex
    resources = []
    def command(argv, **kwargs):
        result = subprocess.run(['docker', *argv], capture_output=True, text=True, timeout=1200, **kwargs)
        with (out / 'commands.jsonl').open('a') as handle:
            handle.write(json.dumps({'argv': ['docker', *argv], 'exit': result.returncode}) + '\n')
        if result.returncode:
            (out / 'failure-command.log').write_text(result.stdout + result.stderr)
            raise RuntimeError('construction proof Docker command failed: ' + argv[0])
        return result.stdout.strip()
    def record():
        (out / 'owned-resources.json').write_text(json.dumps(resources, indent=2) + '\n')
    for kind, identity in [('container', name), ('network', name + '-network')]:
        probe = subprocess.run(['docker', *(['inspect', identity] if kind == 'container' else [kind, 'inspect', identity])], capture_output=True)
        if probe.returncode == 0:
            raise RuntimeError('refusing pre-existing resource')
    cid = None
    network = None
    volumes = []
    try:
        image = json.loads(command(['image', 'inspect', args.image]))[0]
        (out / 'image-identity.json').write_text(json.dumps({'id': image['Id'], 'rootfs': image['RootFS']}, indent=2) + '\n')
        network = command(['network', 'create', '--label', 'uv-real.run=' + name, name + '-network'])
        resources.append({'kind': 'network', 'id': network})
        record()
        cid = command(['create', '--name', name, '--label', 'uv-real.run=' + name,
                       '--network', network, '--entrypoint', '/bin/sleep', args.image, 'infinity'])
        assert len(cid) == 64
        inspected = json.loads(command(['inspect', cid]))[0]
        assert inspected['Image'] == image['Id']
        volumes = [mount['Name'] for mount in inspected['Mounts'] if mount['Type'] == 'volume']
        resources.append({'kind': 'container', 'id': cid, 'image': inspected['Image'], 'volumes': volumes})
        record()
        command(['start', cid])
        command(['exec', cid, 'mkdir', '-p', '/proof'])
        injected_sources = {}
        for filename in ('check_image.py', 'installer_observation.py'):
            source = Path(__file__).parent / 'construction' / filename
            injected_sources[filename] = hashlib.sha256(source.read_bytes()).hexdigest()
            command(['cp', str(source), cid + ':/proof/' + filename])
        (out / 'injected-source-hashes.json').write_text(json.dumps(injected_sources, indent=2) + '\n')
        python = '/usr/share/docassemble/executor-venv/bin/python'
        roots = ['/usr/share/docassemble/executor-venv', '/usr/share/docassemble/uv-python',
                 '/usr/share/docassemble/managed/bundles', '/opt/docassemble-executor', '/docassemble_base']
        denied = []
        for user in ('www-data', 'da-environment'):
            for root in roots:
                result = subprocess.run(['docker', 'exec', '--user', user, cid, '/usr/bin/test', '-w', root], capture_output=True)
                assert result.returncode == 1, (user, root, result.returncode)
                denied.append({'user': user, 'root': root})
        result = subprocess.run(['docker', 'exec', cid, python, '-I', '-B', '/proof/check_image.py', args.profile],
                                capture_output=True, text=True, timeout=1200)
        (out / 'check.stdout').write_text(result.stdout)
        (out / 'check.stderr').write_text(result.stderr)
        (out / 'check.exit').write_text(str(result.returncode) + '\n')
        observation = command(['exec', cid, python, '-I', '-B', '-c',
                               "from pathlib import Path; p=Path('/proof/installer-observation-report.json'); "
                               "print(p.read_text() if p.exists() else '{}')"])
        (out / 'installer-observation-report.json').write_text(observation + '\n')
        assert result.returncode == 0, 'actual image construction check failed'
        checks = json.loads(result.stdout)
        command(['cp', cid + ':/usr/share/docassemble/managed/bundles/manifest.json', str(out / 'manifest.json')])
        (out / 'result.json').write_text(json.dumps({'passed': True, 'image': image['Id'], 'container': cid,
                                                   'checks': checks, 'ownership_denials': denied}, indent=2) + '\n')
    finally:
        if cid:
            command(['rm', '-f', cid])
            resources.append({'cleanup': 'container', 'id': cid, 'exit': 0})
            record()
        for volume in volumes:
            assert not command(['ps', '-aq', '--filter', 'volume=' + volume])
            command(['volume', 'rm', volume])
            resources.append({'cleanup': 'volume', 'id': volume, 'exit': 0})
            record()
        if network:
            command(['network', 'rm', network])
            resources.append({'cleanup': 'network', 'id': network, 'exit': 0})
            record()


if __name__ == '__main__':
    main()
