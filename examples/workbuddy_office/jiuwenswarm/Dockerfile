# syntax=docker/dockerfile:1
# docker build --platform linux/amd64 -f examples/workbuddy_office/jiuwenswarm/Dockerfile -t corsi-jiuwenswarm-office:local .
FROM python:3.12-slim-bookworm AS base
RUN apt-get update && apt-get install -y --no-install-recommends \
    git curl bash ca-certificates xz-utils procps tar gzip ripgrep libgomp1 libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

FROM base AS build
COPY --from=ghcr.io/astral-sh/uv:0.11.2 /uv /usr/local/bin/uv
WORKDIR /build
COPY corsi/ corsi/
RUN uv --version && python -S -c 'from corsi.harness.jiuwenswarm.environment import setup_environment; setup_environment("/opt/jiuwenswarm")'

FROM base
COPY --from=node:20.18.1-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=build /opt/jiuwenswarm /opt/jiuwenswarm
# Keep the grader and agent's shell tools separate from the frozen backend inventory.
RUN /usr/local/bin/python -m pip install --no-cache-dir pytest==8.3.4 'PyYAML>=6' \
    'openpyxl>=3.1' 'pandas>=2.2' 'python-docx>=1.1' 'python-pptx>=0.6.23' \
    'Pillow>=10' 'pdfplumber>=0.11' 'pymupdf>=1.24' 'beautifulsoup4>=4.12'
WORKDIR /opt/jiuwenswarm
COPY corsi/harness/jiuwenswarm/runtime/ runtime/
COPY corsi/harness/jiuwenswarm/sandbox_runner.py ./
RUN printf '%s\n' '#!/bin/sh' 'exec /opt/jiuwenswarm/venv/bin/python -IB /opt/jiuwenswarm/sandbox_runner.py' > run-sandbox && chmod 755 run-sandbox
WORKDIR /workspace
RUN --network=none --mount=type=tmpfs,target=/workspace --mount=type=bind,source=examples/workbuddy_office/jiuwenswarm/probe.py,target=/tmp/probe.py \
    /opt/jiuwenswarm/venv/bin/python -IB /tmp/probe.py
RUN test -z "$(ls -A /workspace)"
CMD ["/opt/jiuwenswarm/run-sandbox"]
