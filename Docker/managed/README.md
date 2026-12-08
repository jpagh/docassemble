# Managed image construction

`image-construction.sh` is a build-time module, sourced by an image adapter. It
never runs during boot, application, or recovery. The legacy default Dockerfile
is unchanged. Callers are `uv-experiment/fixture/image-build.sh` and the non-serving clean
`Docker/managed/construct-clean.sh` via `Docker/managed/Dockerfile`.

## Inputs and sequence

The adapter sets protected absolute `BUNDLE_ROOT`, `EXECUTOR_VENV`, `BUILD_TOOLS`,
`UV_PYTHON_INSTALL_DIR`, and disposable `UV_CACHE_DIR`; supplies immutable
`DOCASSEMBLE_OS_IMAGE` and `DA_REPO_COMMIT` identities; and stages the locked
executor at `/opt/docassemble-executor` with its repository-relative shared
stdlib modules at `/docassemble_base`. The pinned uv executable must already be
on PATH. CPython remains managed **3.14.4**, uv **0.12.21**.

The adapter supplies these shell arrays explicitly:

- `BUNDLE_NAMES`: every retained bundle, including the selected `core-r1` and
  `runtime-r1`. There is no implicit fixture variant in manifest generation.
- `BUNDLE_BUILD_NAMES`: staged local-source projects to wheel-build and attest.
- `INVENTORY_ORDER`: frozen, non-building sync order into the **same** runtime;
  the last entry selects the image's final runtime material.
- `EXECUTOR_SYNC_OPTIONS`: installation selection for the independent frozen
  executor. The fixture explicitly retains editable/dev installation with
  `--link-mode copy`; a non-fixture caller must explicitly choose production
  packaging and qualify its actual installed material.
- `PROTECTED_SERVER_REQUIREMENTS`: exact serving-tool requirements already in
  each project's declared dependencies. Missing requirements fail. No tooling
  is inferred from the inherited `local3.14`; an empty list makes no serving
  claim. Gunicorn is the fixture's choice, not a standard real-image server.
- `COMPATIBLE_SCHEMA_REVISIONS`: explicit schema exceptions; no implicit
  compatibility exemption exists in the shared manifest generator.

Call `provision_managed_python` **before consuming staged application sources**;
then stage the actual bundle projects/sources; `construct_executor`; perform any
adapter-owned source preparation; `construct_bundles`;
`record_bundle_inventories`; finish any explicitly declared adapter inventory
aliases; `write_bundle_manifest`; and `protect_construction` after assigning
runtime/cache ownership. The fixture's copied fault inventory is an explicit
fixture-only expected-state alias, never a shared construction behavior.

## Outputs and constraints

The module retains real local wheel bytes, original public sdist URL/hash
attestations and built wheel hashes, generated projects/frozen locks, inventories
and the established **format-2** manifest outside the runtime and cache. Registry
sdists build once from verified original sources and share only source-identical,
target-compatible attested material. Image native builds retain their separate
3600-second bound; runtime preparation bounds are unchanged. Required missing
bundles, projects, locks, inventories, foreign Python targets, duplicate bundle
names and bundle-directory aliases refuse manifest publication.

Executor/interpreter/bundles/build tools are root-owned and non-writable by
application/build accounts. The single mutable runtime and disposable cache have
separate ownership. Runtime path overlap with inherited tooling, executor,
managed interpreter, retained bundles or cache refuses construction. Boot and
recovery continue to consume existing frozen material through the independent
executor; extraction changes no lifecycle, drain, authorization or health rule.

## Adapter boundary and qualification

Fixture configuration/credentials, lifecycle schema patches, sentinels, source
fault variant, proof-control packaging, desired-state seeding, entrypoint and
service topology stay in the fixture adapter. Proof implementations physically
live in `uv-experiment/fixture/executor/docassemble_executor`; only the fixture
copies this extension into its protected editable executor and installs its CLI.
Native fixture tests explicitly load that same source extension. The production
executor wheel contains neither it nor resumption implementations. Its CLI has
no init-db/fault dispatch and ordinary frozen sync unconditionally forbids builds.
The fixture shares genuine target/staging/guarded-process/lock mechanics, not
production control activation. Its supplemental capture consumes `RuntimeStartup`
from the real successful reconciliation/schema/role qualification before durable
workers start; it never creates that result from status readbacks.

The clean constructor builds actual unpatched three-project wheels once. Empty
user intent retains a separate copy of that exact frozen core closure, not a new
solve or an installation receipt. The independently installed executor explicitly
uses `--no-dev --no-editable --link-mode copy`. There is no serving-tool requirement,
schema exemption, fixture extension/configuration/credential, desired/applied
state or initialization receipt. The construction-only entrypoint deliberately
refuses serving. Inherited `local3.14` remains for independent OS tools; it is not
the selected application runtime.

Run actual installed-material checks with `python3
uv-experiment/run-construction-proof.py --image YOUR_FRESH_UV_REAL_IMAGE --profile
clean --evidence /restricted/new-directory` (also accepts `--profile fixture`).
The clean gate checks real wheel/source equality, installed imports/inventories,
control/state absence, ownership, sole-fault material/target refusals, independent
executor survival after runtime contents/cache removal, and real unprivileged frozen
reconstruction. It makes no serving/readiness assertion. Existing boot and full
independent recovery matrices still qualify the newly built fixture separately.

No uWSGI/mod_wsgi compatibility, empty-installation readiness, browser workflow
or production use follows from construction/native checks. Ticket02 remains open
until current actual-image and fixture regression gates pass; genuine clean
serving integration belongs to ticket03.
