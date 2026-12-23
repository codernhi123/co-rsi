# syntax=docker/dockerfile:1@sha256:4edf897a3ffa55b89f906fc8cc78afdb3f1834cc9c7083565e611a8a7d5fe99e
# Build context: the repository root. Use the project's pyproject.toml and uv.lock.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim@sha256:e5b65587bce7de595f299855d7385fe7fca39b8a74baa261ba1b7147afa78e58 AS framework
ARG APT_MIRROR=""
ARG UV_DEFAULT_INDEX=""
ARG UV_INDEX_URL=""
ARG PIP_INDEX_URL=""
ARG HTTP_PROXY=""
ARG HTTPS_PROXY=""
ARG NO_PROXY=""
RUN if [ -n "$APT_MIRROR" ] && [ -f /etc/apt/sources.list.d/debian.sources ]; then \
      sed -i "s|https\?://deb.debian.org/debian|$APT_MIRROR|g; s|https\?://security.debian.org/debian-security|$APT_MIRROR-security|g" /etc/apt/sources.list.d/debian.sources; \
    fi && \
    apt-get update && apt-get install -y --no-install-recommends git procps \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/corsi-build
ENV UV_PROJECT_ENVIRONMENT=/opt/corsi-env
COPY pyproject.toml uv.lock ./
ARG CORSI_EXTRA=""
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ -n "$UV_DEFAULT_INDEX" ]; then export UV_DEFAULT_INDEX; fi; \
    if [ -n "$UV_INDEX_URL" ]; then export UV_INDEX_URL; fi; \
    if [ -n "$PIP_INDEX_URL" ]; then export PIP_INDEX_URL; fi; \
    if [ -n "$CORSI_EXTRA" ]; then \
      uv sync --locked --no-dev --no-install-project --extra "$CORSI_EXTRA"; \
    else uv sync --locked --no-dev --no-install-project; fi
COPY README.md LICENSE Third_Party_Open_Source_Software_Notice.txt ./
COPY corsi ./corsi
RUN --mount=type=cache,target=/root/.cache/uv \
    uv build --wheel --out-dir /tmp/corsi-wheels && \
    uv pip install --python /opt/corsi-env/bin/python --no-deps /tmp/corsi-wheels/corsi-*.whl
ENV PATH="/opt/corsi-env/bin:$PATH"
WORKDIR /work
RUN corsi agent check --format json
ENTRYPOINT ["/opt/corsi-env/bin/corsi"]
CMD ["--help"]

FROM scratch AS jiuwenswarm-source-cache
FROM framework AS jiuwenswarm
ENV CORSI_JIUWEN_BACKEND=/opt/corsi-backends/jiuwenswarm
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,from=jiuwenswarm-source-cache,target=/opt/corsi-source-cache,readonly \
    set --; \
    if [ -d /opt/corsi-source-cache/jiuwenswarm ]; then \
        set -- --source-cache /opt/corsi-source-cache; \
    fi; \
    corsi agent setup --backend jiuwenswarm --directory "$CORSI_JIUWEN_BACKEND" --format json "$@"
RUN corsi agent check --backend jiuwenswarm --environment "$CORSI_JIUWEN_BACKEND" --format json
# Tasks run with -B in fresh containers: retain read-only import caches in the
# image rather than parsing the large native dependency tree for every question.
# Checked-hash caches retain CPython's source validation; source pins, locks and
# the full per-Task environment checks remain authoritative.
# Keep caches outside all pinned Git checkouts, including those without ignore rules.
ENV PYTHONPYCACHEPREFIX=/opt/corsi-python-cache
RUN "$CORSI_JIUWEN_BACKEND/venv/bin/python" -c \
    'import compileall, os, pathlib, py_compile, re, site; roots = [*map(pathlib.Path, site.getsitepackages()), pathlib.Path(os.environ["CORSI_JIUWEN_BACKEND"]) / "sources"]; excluded = re.compile(r"/(?:tests|examples|docs|\.git)/"); assert all(compileall.compile_dir(str(root), quiet=1, rx=excluded, invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH) for root in roots)'

# Optional Codex dependencies do not change the framework/LiteAgent image.
FROM framework AS codex
ARG UV_HTTP_TIMEOUT=120
RUN --mount=type=cache,target=/root/.cache/uv uv sync --project /opt/corsi-build --locked --inexact --no-dev --no-install-project --extra codex
RUN ln -s "$(python -c 'from codex_cli_bin import bundled_codex_path; print(bundled_codex_path())')" /opt/corsi-env/bin/codex \
    && corsi agent check --backend codex --format json

# The optional prebuilt DSH Runtime wheel does not use a compiler or the upstream checkout.
FROM framework AS dsh
RUN --mount=type=cache,target=/root/.cache/uv uv sync --project /opt/corsi-build --locked --inexact --no-dev --no-install-project --extra dsh

# Install the official distribution from the pinned upstream install manifests.
FROM node:24.22.3-bookworm@sha256:49f7adaf9f1574bc45c20ea317139b39a59d7e758d0e93745e112fd85cb42623 AS pi-install
ARG NPM_CONFIG_REGISTRY=""
ARG HTTP_PROXY=""
ARG HTTPS_PROXY=""
ARG NO_PROXY=""
WORKDIR /opt/corsi-pi
COPY corsi/harness/pi/upstream.json corsi/harness/pi/install.mjs ./
RUN --mount=type=cache,target=/root/.npm \
    if [ -n "$NPM_CONFIG_REGISTRY" ]; then export NPM_CONFIG_REGISTRY; fi; \
    node install.mjs && npm ci --ignore-scripts --no-audit --no-fund

FROM framework AS pi
COPY --from=pi-install /usr/local/bin/node /opt/corsi-pi-node
COPY --from=pi-install /opt/corsi-pi /opt/corsi-pi

# The official Python SDK platform wheel includes the matching Claude Code CLI.
FROM framework AS claude
RUN --mount=type=cache,target=/root/.cache/uv uv sync --project /opt/corsi-build --locked --inexact --no-dev --no-install-project --extra claude
