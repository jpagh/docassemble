"""Test-only repacked releases; these identities are never published core releases."""
import base64
import csv
from email.parser import BytesParser
import hashlib
import io
from pathlib import Path
import zipfile

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name, parse_wheel_filename
from packaging.version import Version


OLDER_IMAGE = '1.10.14+uvreal.1'
UPGRADE = '1.10.14+uvreal.2'
FAULT = '1.10.14+uvreal.3'
NEWER_IMAGE = '1.10.14+uvreal.4'
TRIO = {'docassemble-base', 'docassemble-demo', 'docassemble-webapp'}


def validate_version(version):
    if version not in (OLDER_IMAGE, UPGRADE, FAULT, NEWER_IMAGE) or str(Version(version)) != version:
        raise ValueError('invalid synthetic release identity: ' + version)


def repack_wheel(source, destination, version, *, core_version, overrides=None, declare_server=False):
    """Rewrite validated wheel metadata and RECORD, retaining original source provenance."""
    validate_version(version)
    source = Path(source)
    name, old, build, _tags = parse_wheel_filename(source.name)
    name = canonicalize_name(name)
    if (name not in TRIO | {'docassemble-sentinel-fixture'} or build
            or (name in TRIO and old != Version(core_version))):
        raise ValueError('unexpected synthetic wheel source identity')
    output_version = version if name in TRIO else str(old)
    input_sha256 = hashlib.sha256(source.read_bytes()).hexdigest()
    with zipfile.ZipFile(source) as archive:
        metadata_paths = [p for p in archive.namelist() if p.endswith('.dist-info/METADATA')]
        if len(metadata_paths) != 1:
            raise ValueError('expected one wheel metadata record')
        prefix = metadata_paths[0].removesuffix('METADATA')
        metadata = BytesParser().parsebytes(archive.read(metadata_paths[0]))
        if canonicalize_name(metadata['Name']) != name or metadata['Version'] != str(old):
            raise ValueError('wheel filename and metadata identity mismatch')
        metadata.replace_header('Version', output_version)
        requirements = metadata.get_all('Requires-Dist', [])
        del metadata['Requires-Dist']
        found = set()
        for value in requirements:
            requirement = Requirement(value)
            dependency = canonicalize_name(requirement.name)
            if dependency in TRIO:
                if requirement.url or str(requirement.specifier) != '==' + str(Version(core_version)):
                    raise ValueError('expected coherent exact core dependency: ' + dependency)
                requirement.specifier = type(requirement.specifier)('==' + version)
                value = str(requirement)
                found.add(dependency)
            metadata['Requires-Dist'] = value
        expected = {'docassemble-base', 'docassemble-demo'} if name == 'docassemble-webapp' else {'docassemble-base'} if name in ('docassemble-demo', 'docassemble-sentinel-fixture') else set()
        if found != expected:
            raise ValueError('expected coherent exact core dependency inventory')
        if declare_server and name == 'docassemble-webapp' and not any(canonicalize_name(Requirement(r).name) == 'gunicorn' for r in requirements):
            metadata['Requires-Dist'] = 'gunicorn==23.0.0'
        new_prefix = prefix.replace('-' + str(old) + '.dist-info/', '-' + output_version + '.dist-info/')
        files = {p.replace(prefix, new_prefix, 1) if p.startswith(prefix) else p: archive.read(p)
                 for p in archive.namelist() if not p.endswith('/') and p != prefix + 'RECORD'}
        files[new_prefix + 'METADATA'] = metadata.as_bytes()
    files.update(overrides or {})
    record_path = new_prefix + 'RECORD'
    record = io.StringIO()
    writer = csv.writer(record)
    for path, data in sorted(files.items()):
        writer.writerow([path, 'sha256=' + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('='), len(data)])
    writer.writerow([record_path, '', ''])
    files[record_path] = record.getvalue().encode()
    output = Path(destination) / source.name.replace('-' + str(old) + '-', '-' + output_version + '-', 1)
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        for path, data in sorted(files.items()):
            archive.writestr(path, data)
    return output, {'fixture_only': True, 'not_a_published_registry_release': True,
                    'source_version': str(old), 'version': output_version,
                    'input_filename': source.name, 'output_filename': output.name,
                    'input_sha256': input_sha256,
                    'output_sha256': hashlib.sha256(output.read_bytes()).hexdigest()}
