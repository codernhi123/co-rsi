# Optional OCI sandbox image for `corsi liteagent-acp`.
# Default zero-image host ACP execution does NOT require building this image.
# Build context: the repository root. Uses pyproject.toml and uv.lock.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim@sha256:e5b65587bce7de595f299855d7385fe7fca39b8a74baa261ba1b7147afa78e58 AS liteagent
ARG UV_DEFAULT_INDEX
ARG UV_INDEX_URL
ARG PIP_INDEX_URL
ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY
WORKDIR /opt/corsi-build
ENV UV_PROJECT_ENVIRONMENT=/opt/corsi-env \
    UV_NO_CACHE=1
COPY pyproject.toml uv.lock ./
RUN if [ -n "${UV_DEFAULT_INDEX:-}" ]; then export UV_DEFAULT_INDEX; else unset UV_DEFAULT_INDEX; fi; \
    if [ -n "${UV_INDEX_URL:-}" ]; then export UV_INDEX_URL; else unset UV_INDEX_URL; fi; \
    if [ -n "${PIP_INDEX_URL:-}" ]; then export UV_INDEX_URL="$PIP_INDEX_URL"; else unset PIP_INDEX_URL; fi; \
    if [ -n "${HTTP_PROXY:-}" ]; then export HTTP_PROXY; else unset HTTP_PROXY; fi; \
    if [ -n "${HTTPS_PROXY:-}" ]; then export HTTPS_PROXY; else unset HTTPS_PROXY; fi; \
    if [ -n "${NO_PROXY:-}" ]; then export NO_PROXY; else unset NO_PROXY; fi; \
    uv sync --locked --no-dev --no-install-project
COPY README.md LICENSE Third_Party_Open_Source_Software_Notice.txt ./
COPY corsi ./corsi
# Hatch builds the Lab host templates from the same assets as the source checkout.
COPY examples/kitchen_coop/recipe-local.yaml examples/kitchen_coop/rsi-lab-artifact.yaml ./examples/kitchen_coop/
COPY examples/kitchen_coop/seeds/team ./examples/kitchen_coop/seeds/team
COPY examples/kitchen_coop/src/practice_service.py ./examples/kitchen_coop/src/
COPY examples/tank_arena/recipe-local.yaml examples/tank_arena/rsi-lab-artifact.yaml ./examples/tank_arena/
COPY examples/tank_arena/seed ./examples/tank_arena/seed
COPY examples/tetris_group/recipe-local.yaml examples/tetris_group/rsi-lab-artifact.yaml ./examples/tetris_group/
COPY examples/tetris_group/seed ./examples/tetris_group/seed
COPY examples/werewolf_arena/recipe-local.yaml examples/werewolf_arena/rsi-lab-artifact.yaml ./examples/werewolf_arena/
COPY examples/werewolf_arena/seed ./examples/werewolf_arena/seed
RUN if [ -n "${UV_DEFAULT_INDEX:-}" ]; then export UV_DEFAULT_INDEX; else unset UV_DEFAULT_INDEX; fi; \
    if [ -n "${UV_INDEX_URL:-}" ]; then export UV_INDEX_URL; else unset UV_INDEX_URL; fi; \
    if [ -n "${PIP_INDEX_URL:-}" ]; then export UV_INDEX_URL="$PIP_INDEX_URL"; else unset PIP_INDEX_URL; fi; \
    if [ -n "${HTTP_PROXY:-}" ]; then export HTTP_PROXY; else unset HTTP_PROXY; fi; \
    if [ -n "${HTTPS_PROXY:-}" ]; then export HTTPS_PROXY; else unset HTTPS_PROXY; fi; \
    if [ -n "${NO_PROXY:-}" ]; then export NO_PROXY; else unset NO_PROXY; fi; \
    uv pip install --python /opt/corsi-env/bin/python --no-deps .
ENV PATH="/opt/corsi-env/bin:$PATH"
WORKDIR /work
ENTRYPOINT ["/opt/corsi-env/bin/corsi"]
CMD ["liteagent-acp"]
