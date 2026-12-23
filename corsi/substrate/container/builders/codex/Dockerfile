ARG RUST_IMAGE=rust:1.99.1-bookworm
FROM ${RUST_IMAGE}
RUN apt-get update && apt-get install -y --no-install-recommends clang cmake libcap-dev \
    && rm -rf /var/lib/apt/lists/*
