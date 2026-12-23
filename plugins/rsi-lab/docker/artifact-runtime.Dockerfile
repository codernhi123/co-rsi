ARG BASE=corsi-cannbench-runtime:local
FROM docker:27-cli AS docker_cli
FROM ${BASE}
COPY --from=docker_cli /usr/local/bin/docker /usr/local/bin/docker
WORKDIR /tmp/corsi-package
COPY pyproject.toml ./
COPY LICENSE Third_Party_Open_Source_Software_Notice.txt ./
COPY corsi corsi
COPY examples examples
RUN /opt/rsi-agents/bin/python3 -m pip install --no-cache-dir --no-deps . && rm -rf /tmp/corsi-package
WORKDIR /opt/corsi
