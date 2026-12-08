"""Read the actual fixture adapter with shared function bodies in call order.

Existing shell replay tests still execute the same guard/command regions after
extraction. This is source expansion for tests, not an image payload substitute.
"""
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[3]
BUILD = ROOT / 'Docker/managed'


def construction_script() -> str:
    shared = (BUILD / 'image-construction.sh').read_text()
    adapter = (ROOT / 'uv-experiment/fixture/image-build.sh').read_text()
    functions = dict(re.findall(r'^([a-z_]+)\(\) \{\n(.*?)\n\}\n', shared, re.M | re.S))
    assert len(functions) == 8
    # Remove shell function indentation without touching Python heredoc bodies.
    for name, body in functions.items():
        lines = []
        python = False
        for line in body.splitlines():
            lines.append(line if python else line.removeprefix('    '))
            if "<<'PYTHON'" in line:
                python = True
            elif line == 'PYTHON':
                python = False
        functions[name] = '\n'.join(lines)
    assert 'EXECUTOR_SYNC_OPTIONS=(--link-mode copy)' in adapter
    adapter = adapter.replace('source "$BUILD_TOOLS/image-construction.sh"',
                              'check_python_target() {\n' + functions['check_python_target'] + '\n}\n')
    for name, body in functions.items():
        adapter = re.sub(r'^' + name + r'$', lambda _: body, adapter, flags=re.M)
    return adapter.replace('"${EXECUTOR_SYNC_OPTIONS[@]}"', '--link-mode copy')
