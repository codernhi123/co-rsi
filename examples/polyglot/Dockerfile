# Build with stdin as the entire context. No project, model or task files are copied.
FROM rust:1.90-slim-bookworm
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates curl g++ golang-go nodejs npm openjdk-17-jdk-headless python3 \
    && rm -rf /var/lib/apt/lists/* && ln -s "$(rustc --print sysroot)" /opt/rust
RUN mkdir -p /opt/java /opt/js /opt/cargo && cd /opt/java && \
    for jar in \
      org/junit/platform/junit-platform-console-standalone/1.10.1/junit-platform-console-standalone-1.10.1 \
      org/assertj/assertj-core/3.25.1/assertj-core-3.25.1 \
      org/json/json/20190722/json-20190722 \
      io/reactivex/rxjava2/rxjava/2.2.12/rxjava-2.2.12 \
      org/reactivestreams/reactive-streams/1.0.3/reactive-streams-1.0.3; do \
      curl -fsSLO "https://repo.maven.apache.org/maven2/$jar.jar" || exit 1; \
    done
RUN cd /opt/js && npm install --no-audit --no-fund --ignore-scripts --save-exact \
    jest@29.7.0 babel-jest@29.7.0 @babel/core@7.25.2 @babel/plugin-transform-modules-commonjs@7.25.9
RUN mkdir -p /tmp/prepare/src && cd /tmp/prepare && touch src/lib.rs && \
    printf '%s\n' '[package]' 'name="deps"' 'version="0.1.0"' 'edition="2021"' \
      '[dependencies]' 'time="=0.3.41"' 'anyhow="=1.0.98"' 'rand="=0.8.5"' > Cargo.toml && \
    cargo vendor /opt/vendor > /opt/cargo/config.toml && \
    CARGO_HOME=/opt/cargo /opt/rust/bin/cargo test --offline && \
    cd / && rm -rf /tmp/prepare && touch /opt/polyglot-v1
