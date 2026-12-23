#!/bin/sh
set -eu
# No platform SSH password, model-provider env, or other ambient secret is inherited.
# Model configuration is loaded from the separate Agent home mounted read-only.
exec setpriv --reuid=10001 --regid=10001 --clear-groups \
    env -i HOME=/home/corsi-agent USER=corsi-agent LOGNAME=corsi-agent \
    PATH=/opt/rsi-agents/bin:/usr/local/bin:/usr/bin:/bin LANG=C.UTF-8 \
    TMPDIR="${CORSI_AGENT_TMP:-/tmp}" \
    /usr/local/libexec/corsi-agent-dispatch "$@"
