#!/bin/sh
set -eu
if [ "${1:-}" = "--corsi-agent-probe" ]; then
    exec /opt/rsi-agents/bin/python -c '
import os,json
try:
    with open("/proc/1/environ","rb") as f: f.read(1)
    readable=True
except PermissionError:
    readable=False
print(json.dumps(dict(uid=os.geteuid(), grading_secret_present="CORSI_CANNBENCH_PASSWORD" in os.environ, platform_env_readable=readable)))
'
fi
if [ "${1:-}" = "--corsi-collect-project" ]; then
    exec /opt/rsi-agents/bin/python -c 'import shutil,sys; shutil.copytree(sys.argv[1],sys.argv[2],symlinks=True)' "$2" "$3"
fi
if [ "${1:-}" = "--corsi-stage-tools" ]; then
    shift
    agent_python=/opt/rsi-agents/bin/python
    if [ -x /opt/corsi-backends/jiuwenswarm/venv/bin/python ]; then
        agent_python=/opt/corsi-backends/jiuwenswarm/venv/bin/python
    fi
    exec "$agent_python" /opt/corsi/corsi/adapters/worker/agentic/workswarm_tools.py "$@" --trusted-dir /opt/cannbot
fi
if [ -x /usr/local/bin/jiuwenswarm-process ]; then
    exec /usr/local/bin/jiuwenswarm-process "$@" --trusted-dir /opt/cannbot
fi
exec /opt/rsi-agents/bin/jiuwenswarm-process "$@" --trusted-dir /opt/cannbot
