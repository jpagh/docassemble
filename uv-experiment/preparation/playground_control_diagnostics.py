"""Fixed credential failure protocol only; not proof/event/completion authority.

Never inspect exception content or forward transport bytes. A stage denotes the
operation about to be attempted, not successful completion of that operation.
"""
import json
import subprocess

MAX_DIAGNOSTIC_BYTES = 256
ACTIONS = ('inspect', 'arm', 'event', 'provision', 'revoke')
RUNNER_STAGES = ('chain', 'source', 'admission', 'runtime', 'retained',
                 'material', 'verify', 'spawn', 'transport')
RUNTIME_STAGES = ('source-loader', 'config', 'import-flask', 'import-config',
                  'import-extensions', 'import-database', 'import-redis',
                  'import-writer', 'import-users', 'import-key', 'import-thread',
                  'import-logger', 'sql-init', 'api-compile',
                  'authentication-context', 'redis-identity', 'sql-identity',
                  'issuance', 'context-publication', 'operation', 'origins-publication')
CATEGORIES = ('assertion', 'file-missing', 'permission', 'import', 'runtime',
              'timeout', 'other', 'unavailable')


def category(error):
    # Exact built-in classes only: even a subclass with hostile properties is
    # 'other'. Do not consult names/modules, args or any exception attributes.
    cls = type(error)
    for classes, literal in (((AssertionError,), 'assertion'),
                             ((FileNotFoundError,), 'file-missing'),
                             ((PermissionError,), 'permission'),
                             ((ImportError, ModuleNotFoundError), 'import'),
                             ((RuntimeError,), 'runtime'),
                             ((TimeoutError, subprocess.TimeoutExpired), 'timeout')):
        if any(cls is allowed for allowed in classes):
            return literal
    return 'other'


def envelope(action, stage, failure_category):
    # Reconstruct only known literal objects, not supplied values/subclasses.
    action = next(item for item in ACTIONS if type(action) is str and action == item)
    stage = next(item for item in (*RUNNER_STAGES, *RUNTIME_STAGES, 'unavailable')
                 if type(stage) is str and stage == item)
    failure_category = next(item for item in CATEGORIES
                            if type(failure_category) is str and failure_category == item)
    return {'version': 1, 'action': action, 'stage': stage, 'category': failure_category}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def unavailable(action):
    return envelope(action, 'unavailable', 'unavailable')


def parse(raw, action, *, runtime_only=False):
    """Bound first, require exact canonical shape/types and reemit fixed literals."""
    fallback = unavailable(action)
    if type(raw) not in (bytes, str) or not 0 < len(raw) <= MAX_DIAGNOSTIC_BYTES:
        return fallback
    try:
        value = json.loads(raw)
        if type(value) is not dict or set(value) != {'version', 'action', 'stage', 'category'}:
            return fallback
        if type(value['version']) is not int or value['version'] != 1 or type(value['action']) is not str or value['action'] != action:
            return fallback
        stages = RUNTIME_STAGES if runtime_only else (*RUNNER_STAGES, *RUNTIME_STAGES, 'unavailable')
        if type(value['stage']) is not str or value['stage'] not in stages or type(value['category']) is not str or value['category'] not in CATEGORIES:
            return fallback
        recognized = envelope(action, value['stage'], value['category'])
        expected = canonical(recognized)
        if raw != (expected if type(raw) is bytes else expected.decode('ascii')):
            return fallback
        return recognized
    except (ValueError, TypeError, UnicodeError):
        return fallback
