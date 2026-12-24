# syntax=docker/dockerfile:1@sha256:4edf897a3ffa55b89f906fc8cc78afdb3f1834cc9c7083565e611a8a7d5fe99e
# Build context: the repository root. Use the project's pyproject.toml and uv.lock.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim@sha256:e5b65587bce7de595f299855d7385fe7fca39b8a74baa261ba1b7147afa78e58 AS liteagent
ARG UV_DEFAULT_INDEX=""
ARG UV_INDEX_URL=""
ARG PIP_INDEX_URL=""
ARG HTTP_PROXY=""
ARG HTTPS_PROXY=""
ARG NO_PROXY=""
WORKDIR /opt/corsi-build
ENV UV_PROJECT_ENVIRONMENT=/opt/corsi-env
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ -n "$UV_DEFAULT_INDEX" ]; then export UV_DEFAULT_INDEX; fi; \
    if [ -n "$UV_INDEX_URL" ]; then export UV_INDEX_URL; fi; \
    if [ -n "$PIP_INDEX_URL" ]; then export PIP_INDEX_URL; fi; \
    uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE Third_Party_Open_Source_Software_Notice.txt ./
COPY corsi ./corsi
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ -n "$UV_DEFAULT_INDEX" ]; then export UV_DEFAULT_INDEX; fi; \
    if [ -n "$UV_INDEX_URL" ]; then export UV_INDEX_URL; fi; \
    if [ -n "$PIP_INDEX_URL" ]; then export PIP_INDEX_URL; fi; \
    uv pip install --python /opt/corsi-env/bin/python --no-deps .
ENV PATH="/opt/corsi-env/bin:$PATH"
WORKDIR /work
ENTRYPOINT ["/opt/corsi-env/bin/corsi"]
CMD ["liteagent-acp"]
