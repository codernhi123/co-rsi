FROM corsi-tetris-continuous:local

# Match the official Codex SDK/runtime pinned by this CO-RSI release.
RUN uv --no-cache pip install --python /opt/corsi-env/bin/python \
    'openai-codex==0.172.0'

# Process CLI starts a fresh interpreter for both runs and checkpoint queries.
# Runtime -B prevents writes but still reads these trusted image-owned caches.
RUN /opt/corsi-backends/jiuwenswarm/venv/bin/python -m compileall -q \
    /opt/corsi-backends/jiuwenswarm/sources/jiuwenswarm/jiuwenswarm \
    /opt/corsi-backends/jiuwenswarm/sources/jiuwenswarm/gateway \
    /opt/corsi-backends/jiuwenswarm/sources/agent-core/openjiuwen \
    /opt/corsi-backends/jiuwenswarm/venv/lib

ENTRYPOINT ["/opt/corsi-env/bin/python"]
CMD []
