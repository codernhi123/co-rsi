# syntax=docker/dockerfile:1
# Build context: repository root. Build the framework target in corsi/substrate/container/runtime first.
ARG BASE_IMAGE=corsi-runtime-base:local
FROM ${BASE_IMAGE}
USER root
ENV UV_HTTP_TIMEOUT=300 UV_LINK_MODE=copy
COPY corsi/adapters/benchmark/appworld/requirements.txt /tmp/appworld-requirements.txt
RUN --mount=type=cache,target=/root/.cache/uv \
    uv venv --python /opt/corsi-env/bin/python /opt/appworld-venv \
    && uv pip install --index-url https://pypi.org/simple \
        --python /opt/appworld-venv/bin/python -r /tmp/appworld-requirements.txt
RUN /opt/appworld-venv/bin/appworld install \
    && /opt/appworld-venv/bin/appworld download data --root /opt/appworld
# WorkSwarm's generic experiment pipeline uses this interpreter location.
RUN test -e /opt/rsi-agents || ln -s /opt/corsi-env /opt/rsi-agents
