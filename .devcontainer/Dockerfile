# syntax=docker/dockerfile:1
# managed by template-core. The devcontainer and the CI gate environment (RULE-0077): toolchain only,
# the checkout is bind-mounted at its host path (compose.yaml). Every stack shares this one image;
# a stack's own production image lives in its directory (python/Dockerfile).
FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv
FROM hadolint/hadolint:v2.15.1-debian@sha256:9a3944b7fddcb947d1ffd90829ac1a6e5c30479223358f249d8b96c7d0019e27 AS hadolint
FROM ghcr.io/gitleaks/gitleaks:v8.30.1@sha256:c00b6bd0aeb3071cbcb79009cb16a60dd9e0a7c60e2be9ab65d25e6bc8abbb7f AS gitleaks
# For actionlint (the workflows' `run:` scripts) and the ansible stack's `ansible-test sanity`: both
# skip that check without a word that fails anything when there is no shellcheck.
FROM koalaman/shellcheck:v0.12.0@sha256:58f379f5dc85dd049c9795f66706745f7cf9c8638f5149f4a5b87c0d42de4149 AS shellcheck
# Node (an LTS line) for the node stacks; web/services.yaml runs their dev server on this stage.
FROM node:26.14.0-trixie-slim@sha256:0266f6c9d930c7e62881a56f737231ea23fc02b0e96703da0784a09032f71389 AS node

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
COPY --from=shellcheck /bin/shellcheck /usr/local/bin/shellcheck
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
# --default opted in explicitly: uv marks it a preview feature
RUN uv python install --default --preview-features python-install-default "${PYTHON_VERSION}" \
    && chmod -R a+rX /opt/uv-python
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl git less libatomic1 make openssh-client sudo \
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
    && shellcheck --version && check-jsonschema --version
# The node stacks' package manager, one version for every repo (the stacks' lockfiles name it).
# renovate: datasource=npm depName=pnpm
ARG PNPM_VERSION=12.23.0
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && npm install --global --no-fund --no-audit "pnpm@${PNPM_VERSION}" \
    && rm -rf /root/.npm \
    && node --version && pnpm --version
# GitHub's CLI: dk calls it in the gate (`dk release check-fragments` finds the PR of CI's merge
# commit through `gh api`, D145) with the job's GH_TOKEN. Pinned by version and by each
# architecture's sha256 from the release's checksums file: a version bump needs both checksums
# (the image build fails closed on a mismatch).
# renovate: datasource=github-releases depName=cli/cli
ARG GH_VERSION=2.106.1
ARG GH_SHA256_AMD64=1bbab1a7006c882dcfb729ea48dd592958b0a681b38da26692018f941955266d
ARG GH_SHA256_ARM64=b661012cb007e5bb27ddc95946c1a4280d266f93af0c99cae7623b7480b72024
ARG TARGETARCH
RUN case "${TARGETARCH}" in \
        amd64) sum="${GH_SHA256_AMD64}" ;; \
        arm64) sum="${GH_SHA256_ARM64}" ;; \
        *) echo "gh: no pinned checksum for ${TARGETARCH}" >&2; exit 1 ;; \
    esac \
    && tarball="gh_${GH_VERSION}_linux_${TARGETARCH}.tar.gz" \
    && curl -fsSL -o "/tmp/${tarball}" "https://github.com/cli/cli/releases/download/v${GH_VERSION}/${tarball}" \
    && printf "%s  %s\n" "${sum}" "/tmp/${tarball}" > /tmp/gh.sha256 \
    && sha256sum --check --strict /tmp/gh.sha256 \
    && tar -xzf "/tmp/${tarball}" -C /tmp \
    && install -m 0755 "/tmp/gh_${GH_VERSION}_linux_${TARGETARCH}/bin/gh" /usr/local/bin/gh \
    && rm -rf /tmp/gh.sha256 "/tmp/${tarball}" "/tmp/gh_${GH_VERSION}_linux_${TARGETARCH}" \
    && gh --version
# devkit-core (`dk`), the versioned behaviour every make target calls, pinned by commit: a SHA is
# fully cached, a tag re-resolves the remote on every run (S5). The host's `make repo-check|apply`
# reads this same pin (tools/dev.py), so it lives here only.
# renovate: datasource=git-tags depName=Richard-Lynch/devkit-core packageName=https://github.com/Richard-Lynch/devkit-core version=v0.8.1
ARG DEVKIT_CORE_REF=94823e38cf8bdd73d18a40b61b6c4bfb26327cd8
RUN uv tool install "git+https://github.com/Richard-Lynch/devkit-core@${DEVKIT_CORE_REF}#subdirectory=python" \
    && dk --version
# The bind-mounted checkout belongs to another uid in CI; git must still work in it. Any uid may
# create the venv and install extra interpreters (`make test-on`). Passwordless sudo is the devcontainer
# convention: features (docker-outside-of-docker's socket proxy) need it. Dev image only, never prod.
RUN git config --system safe.directory '*' \
    && useradd --create-home --uid 1000 --shell /bin/bash dev \
    && echo 'dev ALL=(root) NOPASSWD:ALL' > /etc/sudoers.d/dev && chmod 0440 /etc/sudoers.d/dev \
    && mkdir -p /opt/venv /cache/uv /cache/pnpm \
    && chmod 1777 /opt/venv /cache/uv /cache/pnpm /opt/uv-python /opt/uv-python/.temp
# The venv and every cache live outside the checkout, so any uid can run the gate in it.
ENV IN_DEVCONTAINER=1 \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_CACHE_DIR=/cache/uv \
    UV_LINK_MODE=copy \
    PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    RUFF_CACHE_DIR=/tmp/ruff-cache \
    COVERAGE_FILE=/tmp/.coverage \
    PREK_HOME=/tmp/prek \
    pnpm_config_store_dir=/cache/pnpm \
    NPM_CONFIG_UPDATE_NOTIFIER=false
# By name: the devcontainer CLI remaps dev's uid to the host user's on Linux, and a numeric USER
# would then name a uid with no passwd entry (sudo, and with it the docker socket proxy, fail).
# hadolint ignore=DL3066
USER dev
CMD ["sleep", "infinity"]
