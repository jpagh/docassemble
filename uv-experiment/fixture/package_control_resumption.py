"""Image-build-only fixed preparation packaging; manifest declares bytes, not tests.

Executed only at image construction by the parent. Native tests may generate a
synthetic layout; that is not evidence of actual baked origins or runtime success.
"""
import hashlib
import json
from pathlib import Path
import shutil
import sys


def package(source_root, code, executor_code, shared_code, inventory, python):
    sources = {}
    for name in inventory:
        source = source_root / name
        raw = source.read_bytes()
        sources[name] = hashlib.sha256(raw).hexdigest()
        if name.startswith('uv-experiment/preparation/'):
            target = code / Path(name).name
        elif name.startswith('docassemble_webapp/'):
            target = code / 'sources' / name
        else:
            target = (executor_code if name.startswith(('uv-experiment/executor/', 'uv-experiment/fixture/executor/')) else shared_code) / Path(name).name
            assert target.read_bytes() == raw, 'installed firstparty source mismatch'
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
        target.chmod(0o644)
    code.chmod(0o755)
    manifest = code / 'build-sources.json'
    manifest.write_bytes(json.dumps({'format': 1, 'producer_sources': sources, 'python': python},
                                   sort_keys=True, separators=(',', ':'), allow_nan=False).encode())
    manifest.chmod(0o600)
    return sources


def main():
    from docassemble_executor import resumption_capture as producer
    from docassemble_executor.resumption_sources import SOURCE_PATHS, PYTHON
    assert sys.executable == PYTHON, 'unexpected tooling interpreter origin'
    assert sys.version_info[:3] == (3, 14, 4), 'unexpected tooling Python version'
    package(Path('/opt/da-proof-sources'), producer.CODE, producer.EXECUTOR_CODE, producer.SHARED_CODE, SOURCE_PATHS, PYTHON)
    # Firstparty pyc is not retained in this image. Runtime reads current sources;
    # loaded-code checks additionally refuse stale/sourceless code at arm/capture.
    for root in (producer.CODE, producer.EXECUTOR_CODE, producer.SHARED_CODE):
        for cache in root.rglob('__pycache__'):
            shutil.rmtree(cache)
    manifest = producer.decode(producer.trusted_bytes(producer.CODE / 'build-sources.json', private=True))
    producer.checked_fixed_sources({'producer_sources': manifest['producer_sources']})


if __name__ == '__main__':
    main()
