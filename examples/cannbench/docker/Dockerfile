# Public task resources are fetched once at build time, pinned independently of
# platform code; Agent sessions never install or update the shared repositories.
FROM rsi-cannbench:clean@sha256:84c9a40c6083acbccaccbe0a0775a8a5b6ff71a1679bb143eabba77971217d00 AS cannbot-resources
COPY examples/cannbench/docker/cannbot.lock.json /tmp/cannbot.lock.json
COPY examples/cannbench/docker/prepare_cannbot.py /tmp/prepare_cannbot.py
RUN /opt/rsi-agents/bin/python /tmp/prepare_cannbot.py \
    --lock /tmp/cannbot.lock.json --destination /opt/cannbot
COPY examples/cannbench/docker/stage_cannbot_skills.py /tmp/stage_cannbot_skills.py
RUN chmod u+w /opt/cannbot \
    && /opt/rsi-agents/bin/python /tmp/stage_cannbot_skills.py \
    && chmod 555 /opt/cannbot
COPY examples/cannbench/docker/pack_cannbot_index.py /tmp/pack_cannbot_index.py
RUN /opt/rsi-agents/bin/python /tmp/pack_cannbot_index.py


# Build context: the repository root. Credentials and host code are never baked into this image.
FROM rsi-cannbench:clean@sha256:84c9a40c6083acbccaccbe0a0775a8a5b6ff71a1679bb143eabba77971217d00
RUN /opt/rsi-agents/bin/pip install 'paramiko==5.1.0' 'invoke==3.0.3' 'pynacl==1.6.2' \
    'openai>=3.45.0,<4' 'python-dotenv>=1,<2' 'PyYAML>=6,<7' 'requests>=2,<3'
RUN groupadd -g 10001 corsi-agent && \
    useradd -u 10001 -g 10001 -m -s /bin/sh corsi-agent && \
    mkdir -p /opt/private-bench /opt/corsi /work /root/.ssh /run/corsi-private && \
    install -d -o 10001 -g 10001 -m 700 /home/corsi-agent/.jiuwenswarm /home/corsi-agent/.jiuwenswarm/config && \
    chmod 700 /opt/private-bench /root/.ssh /run/corsi-private
COPY --from=cannbot-resources /opt/cannbot /opt/cannbot
COPY LICENSE Third_Party_Open_Source_Software_Notice.txt /opt/corsi/
COPY corsi /opt/corsi/corsi
COPY examples/cannbench/*.py /opt/corsi/examples/cannbench/
COPY examples/cannbench/src /opt/corsi/examples/cannbench/src
COPY examples/cannbench/knowledge /opt/corsi/examples/cannbench/knowledge
COPY examples/cannbench/task /opt/corsi/examples/cannbench/task
COPY examples/cannbench/config /opt/corsi/examples/cannbench/config
RUN --mount=type=bind,source=pyproject.toml,target=/opt/corsi/pyproject.toml,readonly \
    --mount=type=bind,source=examples,target=/opt/corsi/examples,readonly \
    /opt/rsi-agents/bin/pip install --no-deps /opt/corsi
COPY examples/cannbench/docker/entrypoint.sh /usr/local/bin/corsi-product
COPY examples/cannbench/docker/agent.sh /usr/local/bin/corsi-cannforge-agent
COPY examples/cannbench/docker/agent_dispatch.sh /usr/local/libexec/corsi-agent-dispatch
COPY examples/cannbench/docker/launch.py /usr/local/libexec/corsi-launch.py
RUN sed -i 's/\r$//' /usr/local/bin/corsi-product /usr/local/bin/corsi-cannforge-agent /usr/local/libexec/corsi-agent-dispatch \
    && chmod 755 /usr/local/bin/corsi-product /usr/local/bin/corsi-cannforge-agent /usr/local/libexec/corsi-agent-dispatch
ENV PATH="/opt/rsi-agents/bin:/usr/local/bin:$PATH" PYTHONPATH="/opt/corsi" PYTHONDONTWRITEBYTECODE=1 CORSI_CANNBENCH_MODEL_CONFIG=/run/corsi-private/model-config TMPDIR=/work/tmp
WORKDIR /opt/corsi
ENTRYPOINT ["/usr/local/bin/corsi-product"]
CMD ["--help"]
