# syntax=docker/dockerfile:1
# Non-serving construction target; the legacy default image is unchanged.
ARG DOCASSEMBLE_OS_IMAGE=jhpyle/docassemble-os@sha256:9ada5376be7f4fbd1a276406c2bb7304dfa6f315d63cb0094640e2fbf0ecf9eb
FROM ghcr.io/astral-sh/uv:0.12.21 AS uvbin
FROM ${DOCASSEMBLE_OS_IMAGE} AS managed-construction
USER root
ARG DOCASSEMBLE_OS_IMAGE
ARG DA_REPO_COMMIT
COPY --from=uvbin /uv /usr/local/bin/uv
COPY --from=uvbin /uv /usr/local/libexec/uv-pinned
ENV DA_UV_MANAGED=true \
    DA_ENVIRONMENT_USER=da-environment \
    UV_PYTHON_INSTALL_DIR=/usr/share/docassemble/uv-python \
    UV_CACHE_DIR=/var/cache/docassemble/uv \
    DA_BUNDLE_DIR=/usr/share/docassemble/managed/bundles \
    DA_MANAGED_STATE_DIR=/var/lib/docassemble/managed \
    DA_RUN_DIR=/var/run/docassemble \
    PYTHONDONTWRITEBYTECODE=1 \
    PATH=/usr/share/docassemble/executor-venv/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin
# Explicit production inputs only: no fixture, proof, test, .scratch or .pi COPY.
COPY uv-experiment/executor/pyproject.toml uv-experiment/executor/uv.lock /opt/docassemble-executor/
COPY uv-experiment/executor/src /opt/docassemble-executor/src
COPY docassemble_base/docassemble/base/managed*.py /docassemble_base/docassemble/base/
COPY docassemble_base /opt/da-sources/docassemble_base
COPY docassemble_demo /opt/da-sources/docassemble_demo
COPY docassemble_webapp /opt/da-sources/docassemble_webapp
COPY Docker/managed /opt/docassemble-build
RUN DOCASSEMBLE_OS_IMAGE="${DOCASSEMBLE_OS_IMAGE}" DA_REPO_COMMIT="${DA_REPO_COMMIT}" \
    bash /opt/docassemble-build/construct-clean.sh
# Never inherit a serving/bootstrap entrypoint while ticket03 is unqualified.
ENTRYPOINT ["/bin/sh", "-c", "echo 'Construction-only image: serving and installation initialization are not qualified' >&2; exit 64"]
