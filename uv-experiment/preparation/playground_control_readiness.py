"""Read-only control preflight; launch readiness is not an admission lease."""
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from types import SimpleNamespace
import urllib.error
import urllib.request

from docassemble_executor import roles

ROLES = roles.RUNTIME_ROLES + roles.INFRASTRUCTURE_ROLES
SOURCE_NAMES = ('controller.py', 'roles.py', 'admission.py',
                'playground_control_readiness.py', 'playground_install_proof.py')
SAMPLE_LIMIT = 12
MAX_BYTES = 262144


def enum(value, allowed):
    return value if isinstance(value, str) and value in allowed else 'unknown'


def boolean(value):
    return value if type(value) is bool else 'unknown'


def http_code(value):
    return value if type(value) is int and 100 <= value <= 599 else 'unknown'


def mapping(value):
    return value if isinstance(value, dict) else {}


def identities(value):
    value = mapping(value)
    result = {}
    for name in ROLES:
        pairs = value.get(name)
        valid = (isinstance(pairs, list) and len(pairs) <= 128 and
                 all(isinstance(pair, list) and len(pair) == 2 and
                     all(isinstance(item, str) and re.fullmatch(r'[0-9]{1,20}', item) for item in pair)
                     for pair in pairs))
        result[name] = sorted(pairs) if valid else 'unknown'
    return result


def admission(value):
    value = mapping(value)
    return {'mode': enum(value.get('mode'), ('open', 'closed', 'preparing', 'draining', 'mutating')),
            'consumers': boolean(value.get('consumers'))}


def status(value):
    value = mapping(value)
    return {'mode': enum(value.get('mode'), ('normal', 'maintenance', 'recovery')),
            'normal_ready': boolean(value.get('normal_ready'))}


def sanitize_sample(raw):
    """Allowlist only; malformed/missing evidence is unknown, never healthy."""
    raw = mapping(raw)
    http, stored = mapping(raw.get('http')), mapping(raw.get('stored'))
    hashes = mapping(raw.get('source_sha256'))
    return {'observation': enum(raw.get('observation'), ('ok', 'timeout', 'unavailable', 'invalid')),
            'http': dict(status(http), code=http_code(http.get('code')), admission=admission(http.get('admission'))),
            'stored': dict(status(stored), role_processes=identities(stored.get('role_processes'))),
            'admission': admission(raw.get('admission')), 'current': identities(raw.get('current')),
            'ready_health': http_code(raw.get('ready_health')),
            'source_sha256': {name: hashes[name] if isinstance(hashes.get(name), str) and
                              re.fullmatch(r'[0-9a-f]{64}', hashes[name]) else 'unknown' for name in SOURCE_NAMES}}


def read_json(path):
    try:
        with path.open('rb') as handle:
            data = handle.read(MAX_BYTES + 1)
        return mapping(json.loads(data)) if len(data) <= MAX_BYTES else {}
    except (OSError, ValueError):
        return {}


def source_hashes():
    """Bind observed module-source bytes, not a claim about PID1's loaded code."""
    sources = {name: Path(__file__).with_name(name) for name in SOURCE_NAMES[3:]}
    for name in SOURCE_NAMES[:3]:
        spec = importlib.util.find_spec('docassemble_executor.' + name[:-3])
        if spec and spec.origin:
            sources[name] = Path(spec.origin)
    result = {}
    for name, path in sources.items():
        try:
            with path.open('rb') as handle:
                data = handle.read(MAX_BYTES + 1)
            if path.name == name and path.suffix == '.py' and len(data) <= MAX_BYTES:
                result[name] = hashlib.sha256(data).hexdigest()
        except OSError:
            pass
    return result


def collect_sample(paths, base_url='http://127.0.0.1'):
    # Reads are not an atomic snapshot. The parent records the observation span
    # and enforces a whole child deadline, even for a trickling HTTP response.
    raw = {'observation': 'ok', 'stored': read_json(paths.status_file),
           'admission': read_json(paths.state_dir / 'admission.json'),
           'current': roles.process_identities(paths), 'source_sha256': source_hashes()}
    for endpoint in ('/status.json', '/health_check?ready=1'):
        try:
            try:
                response = urllib.request.urlopen(base_url + endpoint, timeout=2)
            except urllib.error.HTTPError as error:
                response = error
            with response:
                code = response.code
                if endpoint == '/status.json':
                    body = response.read(MAX_BYTES + 1)
                    raw['http'] = dict(mapping(json.loads(body)) if len(body) <= MAX_BYTES else {}, code=code)
                else:
                    raw['ready_health'] = code
                    response.read(MAX_BYTES + 1)  # Bounded discard; never retain health bodies.
        except (OSError, ValueError):
            raw['observation'] = 'unavailable'
    return sanitize_sample(raw)


def bounded_sample(paths, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return sanitize_sample({'observation': 'timeout'})
    try:
        result = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--sample',
                                 str(paths.state_dir), str(paths.run_dir), str(paths.status_file)],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                check=False, timeout=min(5, remaining))
        if result.returncode or len(result.stdout) > MAX_BYTES:
            return sanitize_sample({'observation': 'invalid'})
        return sanitize_sample(json.loads(result.stdout))
    except subprocess.TimeoutExpired:
        return sanitize_sample({'observation': 'timeout'})
    except (OSError, ValueError):
        return sanitize_sample({'observation': 'unavailable'})


def capture_control_readiness(paths, evidence, point):
    assert point == 'before-stop'
    started = time.monotonic()
    sample = bounded_sample(paths, started + 5)
    (evidence / 'control-readiness-before-stop.json').write_text(json.dumps(
        {'point': point, 'elapsed_seconds': round(time.monotonic() - started, 3), 'sample': sample}, indent=2))
    return sample


def wait_for_control_ready(paths, evidence, timeout=60):
    """Exact public predicate only; never retry login or mutate admission."""
    started = time.monotonic()
    deadline = started + timeout
    samples, count, after_stop = [], 0, None
    while time.monotonic() < deadline:
        begin = time.monotonic()
        sample = bounded_sample(paths, deadline)
        count += 1
        samples.append({'point': 'after-stop' if count == 1 else 'readiness',
                        'begin_seconds': round(begin - started, 3),
                        'end_seconds': round(time.monotonic() - started, 3), 'sample': sample})
        if count == 1:
            after_stop = samples[-1]
        samples = samples[-SAMPLE_LIMIT:]
        satisfied = (sample['http']['code'] == 200 and sample['http']['mode'] == 'normal' and
                     sample['http']['normal_ready'] is True and sample['ready_health'] == 200)
        if satisfied and time.monotonic() < deadline:
            outcome = 'ready'
            break
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.2, remaining))  # Predicate polling, not a blind stabilization delay.
    else:
        outcome = 'deadline'
    report = {'outcome': outcome, 'timeout_seconds': timeout, 'sample_count': count,
              'after_stop': after_stop, 'samples': samples}
    (evidence / 'control-readiness.json').write_text(json.dumps(report, indent=2))
    if outcome != 'ready':
        raise RuntimeError('control readiness deadline; see control-readiness.json (unknown evidence is not ready)')
    return samples[-1]['sample']


if __name__ == '__main__':
    assert len(sys.argv) == 5 and sys.argv[1] == '--sample'
    paths = SimpleNamespace(state_dir=Path(sys.argv[2]), run_dir=Path(sys.argv[3]), status_file=Path(sys.argv[4]))
    print(json.dumps(collect_sample(paths)))
