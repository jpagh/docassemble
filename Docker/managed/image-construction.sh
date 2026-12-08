#!/bin/bash
# Shared build-time construction. Adapters stage declared sources/projects and
# supply explicit arrays; this module never seeds installation state or config.
set -euo pipefail

provision_managed_python() {
    mkdir -p "$UV_PYTHON_INSTALL_DIR" "$UV_CACHE_DIR" "$BUNDLE_ROOT"
    MANAGED_PYTHON_VERSION=3.14.4
    uv python install "$MANAGED_PYTHON_VERSION"
    uv --version
    UV_PYTHON=$(uv python find --managed-python "$MANAGED_PYTHON_VERSION")
    export UV_PYTHON UV_PYTHON_DOWNLOADS=never
    "$UV_PYTHON" - "$UV_PYTHON_INSTALL_DIR" "$MANAGED_PYTHON_VERSION" <<'PYTHON'
from pathlib import Path
import sys
assert Path(sys.executable).resolve().is_relative_to(Path(sys.argv[1]).resolve())
assert '.'.join(map(str, sys.version_info[:3])) == sys.argv[2]
PYTHON
    check_python_target /opt/docassemble-executor
}

# Bootstrap uses only stdlib modules from protected source inputs. Keep this
# check before source consumption and immediately before every frozen sync.
check_python_target() {
    "$UV_PYTHON" - "$1" <<'PYTHON'
from pathlib import Path
import sys
sys.path[:0] = ['/opt/docassemble-executor/src', '/docassemble_base']
from docassemble_executor.bundles import verify_python_target
bundle = Path(sys.argv[1])
assert verify_python_target(bundle / 'pyproject.toml', bundle / 'uv.lock'), 'retained project and lock Python target mismatch'
PYTHON
}

construct_executor() {
    check_python_target /opt/docassemble-executor
    UV_PROJECT_ENVIRONMENT="$EXECUTOR_VENV" uv sync --frozen "${EXECUTOR_SYNC_OPTIONS[@]}" --project /opt/docassemble-executor
    chown -R root:root /opt/docassemble-executor /docassemble_base "$EXECUTOR_VENV"
    chmod -R go-w /opt/docassemble-executor /docassemble_base "$EXECUTOR_VENV"
    DA_RUNTIME_VENV=$("$EXECUTOR_VENV/bin/python" -c 'from docassemble_executor.paths import ExecutorPaths; print(ExecutorPaths.from_env().runtime_venv)')
    export DA_RUNTIME_VENV
    RUNTIME_VENV="$DA_RUNTIME_VENV"
    "$EXECUTOR_VENV/bin/python" - "$EXECUTOR_VENV" "$UV_PYTHON" "$BUNDLE_ROOT" "${BUNDLE_NAMES[@]}" <<'PYTHON'
from pathlib import Path
import sys
import os
import tomllib
from docassemble.base.managed_python import python_requires
from docassemble_executor.paths import ExecutorPaths
paths = ExecutorPaths.from_env()
assert Path(sys.executable).resolve() == Path(sys.argv[2]).resolve()
runtime = paths.runtime_venv.resolve()
protected = [paths.da_root / 'local3.14', Path(sys.argv[1]), Path(sys.argv[2]).resolve().parent.parent,
             Path(os.environ['UV_PYTHON_INSTALL_DIR']), paths.bundles_dir, paths.cache_dir]
for root in protected:
    root = root.resolve()
    assert not runtime.is_relative_to(root) and not root.is_relative_to(runtime), 'managed runtime overlaps protected material'
for template in [Path('/opt/docassemble-executor/pyproject.toml'), *(Path(sys.argv[3]) / name / 'pyproject.toml' for name in sys.argv[4:])]:
    assert tomllib.loads(template.read_text())['project']['requires-python'] == python_requires()
PYTHON
}

# Required Python serving tools are explicit protected project inputs. An empty
# list is allowed only for a construction profile making no serving claim.
check_server_requirements() {
    "$EXECUTOR_VENV/bin/python" - "$BUNDLE_ROOT" "${#BUNDLE_NAMES[@]}" "${BUNDLE_NAMES[@]}" "${PROTECTED_SERVER_REQUIREMENTS[@]}" <<'PYTHON'
from pathlib import Path
import sys
import tomllib
count = int(sys.argv[2])
for name in sys.argv[3:3 + count]:
    dependencies = tomllib.loads((Path(sys.argv[1]) / name / 'pyproject.toml').read_text())['project']['dependencies']
    assert all(requirement in dependencies for requirement in sys.argv[3 + count:]), 'protected server requirement missing'
PYTHON
}

construct_bundles() {
    check_server_requirements
    for name in "${BUNDLE_BUILD_NAMES[@]}"; do
        "$EXECUTOR_VENV/bin/python" "$BUILD_TOOLS/materialize_wheels.py" "$BUNDLE_ROOT/$name"
    done
    for name in "${BUNDLE_NAMES[@]}"; do
        (cd "$BUNDLE_ROOT/$name" && uv lock)
    done
    check_python_target "$BUNDLE_ROOT/core-r1"
    REGISTRY_BUILDS=$(mktemp -d)
    "$EXECUTOR_VENV/bin/python" "$BUILD_TOOLS/materialize_wheels.py" "$BUNDLE_ROOT/core-r1" --build-registry-sdists "$REGISTRY_BUILDS/wheels"
    for name in "${BUNDLE_BUILD_NAMES[@]}"; do
        "$EXECUTOR_VENV/bin/python" "$BUILD_TOOLS/materialize_wheels.py" "$BUNDLE_ROOT/$name" --retain-built "$REGISTRY_BUILDS/wheels"
        (cd "$BUNDLE_ROOT/$name" && uv lock)
    done
    rm -rf "$REGISTRY_BUILDS"
    check_python_target "$BUNDLE_ROOT/core-r1"
    UV_PROJECT_ENVIRONMENT="$RUNTIME_VENV" uv sync --frozen --project "$BUNDLE_ROOT/core-r1"
}

record_bundle_inventories() {
    for name in "${INVENTORY_ORDER[@]}"; do
        check_python_target "$BUNDLE_ROOT/$name"
        UV_PROJECT_ENVIRONMENT="$RUNTIME_VENV" uv sync --frozen --no-build --project "$BUNDLE_ROOT/$name"
        "$EXECUTOR_VENV/bin/python" -c 'import json,sys; from pathlib import Path; from docassemble_executor.inventory import inspect_environment, inspect_material; p=Path(sys.argv[1]); print(json.dumps({"distributions": inspect_environment(p), "files": inspect_material(p)}, sort_keys=True))' "$RUNTIME_VENV" > "$BUNDLE_ROOT/$name/inventory.json"
    done
    "$EXECUTOR_VENV/bin/python" - "$RUNTIME_VENV/bin/python" <<'PYTHON'
from pathlib import Path
import sys
assert Path(sys.argv[1]).resolve() == Path(sys.executable).resolve()
PYTHON
}

write_bundle_manifest() {
    local core_versions python_version uv_version
    core_versions=$("$RUNTIME_VENV/bin/python" -c "import importlib.metadata as m, json; print(json.dumps({d: m.version(d) for d in ['docassemble.base','docassemble.demo','docassemble.webapp']}))")
    python_version=$("$RUNTIME_VENV/bin/python" -c "import sys; print('.'.join(str(p) for p in sys.version_info[:3]))")
    uv_version=$(uv --version | awk '{print $2}')
    local options=() name revision
    for name in "${BUNDLE_NAMES[@]}"; do options+=(--bundle "$name"); done
    for revision in "${COMPATIBLE_SCHEMA_REVISIONS[@]}"; do options+=(--compatible-schema-revision "$revision"); done
    "$EXECUTOR_VENV/bin/python" "$BUILD_TOOLS/generate_manifest.py" \
        --output "$BUNDLE_ROOT/manifest.json" \
        --base-image "${DOCASSEMBLE_OS_IMAGE:?immutable base image identity required}" \
        --repo-commit "${DA_REPO_COMMIT:?source identity required}" \
        --uv-version "$uv_version" --python-version "$python_version" \
        --core-versions "$core_versions" --bundles-dir "$BUNDLE_ROOT" "${options[@]}"
}

protect_construction() {
    chown -R root:root "$BUNDLE_ROOT" "$EXECUTOR_VENV" "$UV_PYTHON_INSTALL_DIR" /opt/docassemble-executor "$BUILD_TOOLS"
    chmod -R go-w "$BUNDLE_ROOT" "$EXECUTOR_VENV" "$UV_PYTHON_INSTALL_DIR" /opt/docassemble-executor "$BUILD_TOOLS"
    chmod -R a+rX "$RUNTIME_VENV" "$BUNDLE_ROOT" "$EXECUTOR_VENV" "$UV_PYTHON_INSTALL_DIR" /opt/docassemble-executor "$BUILD_TOOLS"
}
