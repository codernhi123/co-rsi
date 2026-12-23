#!/bin/sh
set -eu
umask 077
mkdir -p /work/runs /work/tmp
chmod 711 /work /work/tmp
chmod 700 /work/runs
mkdir -p /home/corsi-agent/.jiuwenswarm/agent
chown 0:0 /home/corsi-agent/.jiuwenswarm /home/corsi-agent/.jiuwenswarm/agent
chmod 700 /home/corsi-agent/.jiuwenswarm /home/corsi-agent/.jiuwenswarm/agent
chown 10001:10001 /home/corsi-agent/.jiuwenswarm /home/corsi-agent/.jiuwenswarm/agent
for corsiModelFile in config.yaml .env; do
    if [ -f "/run/corsi-private/model-config/$corsiModelFile" ]; then
        cp --remove-destination "/run/corsi-private/model-config/$corsiModelFile" \
            "/home/corsi-agent/.jiuwenswarm/config/$corsiModelFile"
        chmod 600 "/home/corsi-agent/.jiuwenswarm/config/$corsiModelFile"
        chown 10001:10001 "/home/corsi-agent/.jiuwenswarm/config/$corsiModelFile"
    fi
done
exec /opt/rsi-agents/bin/python /usr/local/libexec/corsi-launch.py "$@" \
    --agent-execution local --agent-command /usr/local/bin/corsi-cannforge-agent \
    --agent-uid 10001 --resource-root /opt/cann-resources
