#!/bin/bash
# Construction only: real source artifacts, no installation/DB/serving authority.
set -euo pipefail
BUNDLE_ROOT=/usr/share/docassemble/managed/bundles
EXECUTOR_VENV=/usr/share/docassemble/executor-venv
SOURCE_ROOT=/opt/da-sources
BUILD_TOOLS=/opt/docassemble-build
BUNDLE_NAMES=(core-r1)
BUNDLE_BUILD_NAMES=(core-r1)
EXECUTOR_SYNC_OPTIONS=(--no-dev --no-editable --link-mode copy)
PROTECTED_SERVER_REQUIREMENTS=()
COMPATIBLE_SCHEMA_REVISIONS=()
source "$BUILD_TOOLS/image-construction.sh"
provision_managed_python
mkdir -p "$BUNDLE_ROOT/core-r1/sources"
for project in docassemble_base docassemble_demo docassemble_webapp; do
    cp -a "$SOURCE_ROOT/$project" "$BUNDLE_ROOT/core-r1/sources/"
done
cat > "$BUNDLE_ROOT/core-r1/pyproject.toml" <<'PROJECT'
[project]
name = "docassemble-core-bundle"
version = "0.0.0"
requires-python = "==3.14.*"
dependencies = ["docassemble.base", "docassemble.demo", "docassemble.webapp"]
[tool.uv]
package = false
[tool.uv.sources]
"docassemble.base" = { path = "sources/docassemble_base" }
"docassemble.demo" = { path = "sources/docassemble_demo" }
"docassemble.webapp" = { path = "sources/docassemble_webapp" }
PROJECT
construct_executor
construct_bundles
# Empty user intent consumes the exact frozen core closure, not another solve.
# Separate retained roots remain distinct from the one application environment.
cp -a "$BUNDLE_ROOT/core-r1" "$BUNDLE_ROOT/runtime-r1"
BUNDLE_NAMES=(core-r1 runtime-r1)
INVENTORY_ORDER=(core-r1 runtime-r1)
record_bundle_inventories
write_bundle_manifest
useradd --system --home-dir /var/lib/docassemble-build --create-home --shell /usr/sbin/nologin da-environment
chown -R da-environment:da-environment "$RUNTIME_VENV" "$UV_CACHE_DIR"
protect_construction
chown -R root:root "$SOURCE_ROOT"
chmod -R go-w "$SOURCE_ROOT"
chmod -R a+rX "$SOURCE_ROOT"
chown root:root /usr/local/bin/uv /usr/local/libexec/uv-pinned
chmod 755 /usr/local/bin/uv /usr/local/libexec/uv-pinned
# No desired/applied/initialized/journal/configuration or healthy receipts exist.
