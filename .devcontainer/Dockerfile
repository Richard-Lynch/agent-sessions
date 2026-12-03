# syntax=docker/dockerfile:1
# managed by template-core. The devcontainer and the CI gate environment (RULE-0077): toolchain only,
# the checkout is bind-mounted at its host path (compose.yaml). Every stack shares this one image;
# a stack's own production image lives in its directory (python/Dockerfile).
FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv
FROM hadolint/hadolint:v2.15.1-debian@sha256:9a3944b7fddcb947d1ffd90829ac1a6e5c30479223358f249d8b96c7d0019e27 AS hadolint
FROM ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f AS gitleaks

FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0 AS dev
# The interpreter: the python stack's minor (compose.yaml passes it from the answers), installed by
# uv (RULE-0078). `python`/`python3` go on every user's PATH; the core's tools/*.py need only it.
ARG PYTHON_VERSION=3.14
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    UV_PYTHON_BIN_DIR=/usr/local/bin \
    UV_PYTHON_PREFERENCE=only-managed \
    UV_TOOL_DIR=/opt/uv-tools \
    UV_TOOL_BIN_DIR=/usr/local/bin
COPY --from=uv /uv /uvx /usr/local/bin/
COPY --from=hadolint /bin/hadolint /usr/local/bin/hadolint
COPY --from=gitleaks /usr/bin/gitleaks /usr/local/bin/gitleaks
# --default opted in explicitly: uv marks it a preview feature
RUN uv python install --default --preview-features python-install-default "${PYTHON_VERSION}" \
    && chmod -R a+rX /opt/uv-python
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git less make openssh-client sudo \
    && rm -rf /var/lib/apt/lists/*
# The core's hook tools (.pre-commit-config.yaml, language: system), one version each, here only.
# renovate: datasource=pypi depName=prek
ARG PREK_VERSION=0.5.11
# renovate: datasource=pypi depName=copier
ARG COPIER_VERSION=9.19.1
# renovate: datasource=pypi depName=typos
ARG TYPOS_VERSION=1.52.2
# renovate: datasource=pypi depName=zizmor
ARG ZIZMOR_VERSION=1.32.0
# renovate: datasource=pypi depName=actionlint-py
ARG ACTIONLINT_VERSION=1.7.12.25
# renovate: datasource=pypi depName=check-jsonschema
ARG CHECK_JSONSCHEMA_VERSION=0.39.0
RUN uv tool install "prek==${PREK_VERSION}" \
    && uv tool install "copier==${COPIER_VERSION}" \
    && uv tool install "typos==${TYPOS_VERSION}" \
    && uv tool install "zizmor==${ZIZMOR_VERSION}" \
    && uv tool install "actionlint-py==${ACTIONLINT_VERSION}" \
    && uv tool install --with json5 "check-jsonschema==${CHECK_JSONSCHEMA_VERSION}" \
    && prek --version && copier --version && make --version && hadolint --version \
    && gitleaks version && typos --version && zizmor --version && actionlint --version \
    && check-jsonschema --version
# devkit-core (`dk`), the versioned behaviour every make target calls, pinned by commit: a SHA is
# fully cached, a tag re-resolves the remote on every run (S5). The host's `make repo-check|apply`
# reads this same pin (tools/dev.py), so it lives here only.
# renovate: datasource=git-tags depName=Richard-Lynch/devkit-core packageName=https://github.com/Richard-Lynch/devkit-core version=v0.5.1
ARG DEVKIT_CORE_REF=71a8a9f47580d913d06181403806a2aa5842f5ae
RUN uv tool install "git+https://github.com/Richard-Lynch/devkit-core@${DEVKIT_CORE_REF}" \
    && dk --version
# The bind-mounted checkout belongs to another uid in CI; git must still work in it. Any uid may
# create the venv and install extra interpreters (`make test-on`). Passwordless sudo is the devcontainer
# convention: features (docker-outside-of-docker's socket proxy) need it. Dev image only, never prod.
RUN git config --system safe.directory '*' \
    && useradd --create-home --uid 1000 --shell /bin/bash dev \
    && echo 'dev ALL=(root) NOPASSWD:ALL' > /etc/sudoers.d/dev && chmod 0440 /etc/sudoers.d/dev \
    && mkdir -p /opt/venv /cache/uv \
    && chmod 1777 /opt/venv /cache/uv /opt/uv-python /opt/uv-python/.temp
# The venv and every cache live outside the checkout, so any uid can run the gate in it.
ENV IN_DEVCONTAINER=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_CACHE_DIR=/cache/uv \
    UV_LINK_MODE=copy \
    PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    RUFF_CACHE_DIR=/tmp/ruff-cache \
    COVERAGE_FILE=/tmp/.coverage \
    PREK_HOME=/tmp/prek
# By name: the devcontainer CLI remaps dev's uid to the host user's on Linux, and a numeric USER
# would then name a uid with no passwd entry (sudo, and with it the docker socket proxy, fail).
# hadolint ignore=DL3066
USER dev
CMD ["sleep", "infinity"]
