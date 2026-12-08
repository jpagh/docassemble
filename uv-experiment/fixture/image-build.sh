#!/bin/bash
# Build-time materialization of retained bundles and the executor tooling venv.
# This script runs only during image build; it never runs in recovery.
set -euo pipefail

BUNDLE_ROOT=/usr/share/docassemble/managed/bundles
EXECUTOR_VENV=/usr/share/docassemble/executor-venv
SOURCE_ROOT=/opt/da-sources
FIXTURE=/opt/docassemble-fixture

export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-/usr/share/docassemble/uv-python}"
export UV_CACHE_DIR="${UV_CACHE_DIR:-/var/cache/docassemble/uv}"

BUILD_TOOLS=/opt/docassemble-build
BUNDLE_NAMES=(core-r1 runtime-r1 runtime-r2 runtime-fault)
BUNDLE_BUILD_NAMES=(core-r1 runtime-r1 runtime-r2)
INVENTORY_ORDER=(core-r1 runtime-r2 runtime-r1)
EXECUTOR_SYNC_OPTIONS=(--link-mode copy)
PROTECTED_SERVER_REQUIREMENTS=(gunicorn==23.0.0)
COMPATIBLE_SCHEMA_REVISIONS=(fixture_advanced_revision)
source "$BUILD_TOOLS/image-construction.sh"

echo "image-build: installing pinned CPython"
provision_managed_python

echo "image-build: materializing bundle sources"
for name in core-r1 runtime-r1 runtime-r2; do
    mkdir -p "$BUNDLE_ROOT/$name/sources"
    for project in docassemble_base docassemble_demo docassemble_webapp; do
        cp -a "$SOURCE_ROOT/$project" "$BUNDLE_ROOT/$name/sources/"
    done
done
cp "$FIXTURE/bundles/core/pyproject.toml" "$BUNDLE_ROOT/core-r1/pyproject.toml"
cp "$FIXTURE/bundles/runtime/pyproject.toml" "$BUNDLE_ROOT/runtime-r1/pyproject.toml"
cp "$FIXTURE/bundles/runtime-r2/pyproject.toml" "$BUNDLE_ROOT/runtime-r2/pyproject.toml"
for name in runtime-r1 runtime-r2; do
    cp "$FIXTURE/fixture_advanced_revision.py" "$BUNDLE_ROOT/$name/sources/docassemble_webapp/docassemble/webapp/alembic/versions/"
    cp -a "$FIXTURE/sentinel-user" "$BUNDLE_ROOT/$name/sources/"
    cp -a "$FIXTURE/sentinel-preloaded" "$BUNDLE_ROOT/$name/sources/"
done
cp -a "$FIXTURE/slowfixture" "$BUNDLE_ROOT/runtime-r2/sources/"

cp -a "$BUNDLE_ROOT/runtime-r2" "$BUNDLE_ROOT/runtime-fault"

echo "image-build: syncing the independent executor venv"
# This adapter deliberately retains editable/dev tooling for source-bound proofs.
construct_executor
# The fixture entrypoint is physically absent from the production wheel.
printf '#!%s/bin/python\nfrom docassemble_executor.fixture_cli import main\nraise SystemExit(main())\n' "$EXECUTOR_VENV" > "$EXECUTOR_VENV/bin/da-executor"
chmod 755 "$EXECUTOR_VENV/bin/da-executor"
# Generate a fixed code-owned byte declaration and check actual tooling origins.
# The manifest does not assert that tests or real PID1 event capture ran.
mkdir -p /opt/da-proof-sources/uv-experiment
ln -s /opt/docassemble-executor /opt/da-proof-sources/uv-experiment/executor
mkdir -p /opt/da-proof-sources/uv-experiment/fixture/executor
ln -s /opt/docassemble-executor/src/docassemble_executor /opt/da-proof-sources/uv-experiment/fixture/executor/docassemble_executor
ln -s /docassemble_base /opt/da-proof-sources/docassemble_base
ln -s /opt/da-sources/docassemble_webapp /opt/da-proof-sources/docassemble_webapp
"$EXECUTOR_VENV/bin/python" -I -B "$FIXTURE/package_control_resumption.py"

# Explicit test-only DB intent is seeded after create_tables, before web startup.
# Production sources are untouched; only these disposable staged wheels contain it.
"$EXECUTOR_VENV/bin/python" "$FIXTURE/seed_lifecycle_sources.py" "$BUNDLE_ROOT"

echo "image-build: retaining wheels, locks and attested source material"
construct_bundles

echo "image-build: recording actual inventories in the single runtime venv"
record_bundle_inventories
# The fault variant deliberately consumes the same expected inventory as r2.
cp "$BUNDLE_ROOT/runtime-r2/inventory.json" "$BUNDLE_ROOT/runtime-fault/inventory.json"

echo "image-build: rendering fixture configuration"
"$RUNTIME_VENV/bin/python" "$FIXTURE/config/render_config.py" \
    "$FIXTURE/config/config.yml.dist" \
    "$FIXTURE/config/config-extras.yml" \
    /usr/share/docassemble/config/config.yml

echo "image-build: writing retained-bundle manifest"
write_bundle_manifest

# These are build tools, not runtime dependencies retained in the bundles.
# The adjacent manifest pins exact universal wheels, immutable URLs and SHA256s.
PLAYGROUND_TOOLING=/usr/share/docassemble/playground-tooling/wheels
install -d -m 755 "$PLAYGROUND_TOOLING"
while read -r wheel sha256 url; do
    [[ -z "$wheel" || "$wheel" == \#* ]] && continue
    source=$(mktemp "$PLAYGROUND_TOOLING/.download.XXXXXX")
    if ! curl --fail --silent --show-error --location --retry 3 \
        --connect-timeout 30 --max-time 300 --proto '=https' --proto-redir '=https' \
        --output "$source" "${url}${wheel}"; then
        echo "image-build: Playground tooling download failed: $wheel" >&2
        rm -f "$source"
        exit 1
    fi
    if [[ ! -s "$source" ]]; then
        echo "image-build: required Playground tooling wheel missing or empty: $wheel" >&2
        rm -f "$source"
        exit 1
    fi
    if ! printf '%s  %s\n' "$sha256" "$source" | sha256sum --check --status; then
        echo "image-build: Playground tooling SHA256 mismatch: $wheel (expected $sha256)" >&2
        rm -f "$source"
        exit 1
    fi
    install -m 644 "$source" "$PLAYGROUND_TOOLING/$wheel"
    rm -f "$source"
done < "$FIXTURE/playground-tooling-wheels.txt"
chown -R root:root /usr/share/docassemble/playground-tooling
# Explicitly empty configuration is NOT defaulted/repaired at runtime.
install -d -m 700 -o www-data -g www-data /var/lib/docassemble/playground-site

echo "image-build: finalizing permissions"
mkdir -p /var/lib/docassemble/managed /var/run/docassemble
printf '%s\n' '{"revision":"r1","core_baseline":"r1","packages":["docassemble-sentinel-fixture","sentinel-preloaded-fixture"]}' > /var/lib/docassemble/managed/desired.json
chmod 755 /var/lib/docassemble/managed
for directory in /usr/share/docassemble/config /usr/share/docassemble/log /usr/share/docassemble/files /usr/share/docassemble/backup; do
    if [ -d "$directory" ]; then
        chown -R www-data:www-data "$directory"
    fi
done
useradd --system --home-dir /var/lib/docassemble-build --create-home --shell /usr/sbin/nologin da-environment
chown -R da-environment:da-environment "$RUNTIME_VENV" "$UV_CACHE_DIR"
chown da-environment:da-environment /var/log/docassemble-uv-invocations.log
chown -R root:root /opt/docassemble-control-resumption
chmod -R go-w /opt/docassemble-control-resumption
protect_construction
chown -R root:root /opt/docassemble-fixture /usr/local/bin/uv /usr/local/libexec/uv-pinned
chmod -R go-w /opt/docassemble-fixture
chmod -R a+rX /opt/docassemble-fixture
rm -f /usr/share/docassemble/config/config.yml.tmp

echo "image-build: done"
cat "$BUNDLE_ROOT/manifest.json"
