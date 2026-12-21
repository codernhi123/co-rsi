# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Isolated TextWorld entry point. No CO-RSI imports or model credentials."""

import json
import random
import socket
import sys
from importlib.metadata import version

LIMIT = 50
VERSIONS = {"alfworld": "0.4.2", "textworld": "1.8.0", "fast-downward-textworld": "20.6.4"}


def validate_actions(actions):
    if not isinstance(actions, list) or len(actions) > LIMIT:
        raise ValueError("ALFWorld needs at most 50 actions")
    for command in actions:
        if not isinstance(command, str) or not command.strip():
            raise ValueError("Expected nonempty ALFWorld action")
        if len(command) > 512 or command.splitlines() != [command]:
            raise ValueError("Expected one ALFWorld text command")
    return actions


class Episode:
    def __init__(self, game):
        if any(version(package) != expected for package, expected in VERSIONS.items()):
            raise ValueError("ALFWorld simulator version mismatch")
        import numpy as np
        import textworld
        from alfworld.agents.environment.alfred_tw_env import AlfredDemangler
        from textworld.envs.pddl import PddlEnv

        random.seed(42)
        np.random.seed(42)
        textworld.g_rng.set_seed(42)
        infos = textworld.EnvInfos(won=True, admissible_commands=True)
        self.env = AlfredDemangler(PddlEnv(infos), shuffle=False)
        self.env.load(game)
        self.state = self.env.reset()
        self.actions = []
        self.done = self.state["won"]

    def observe(self):
        return dict(
            observation=self.state["feedback"],
            admissible_commands=[] if self.done else self.state["admissible_commands"],
            steps=len(self.actions),
            done=self.done,
            won=self.state["won"],
        )

    def step(self, command):
        if self.done:
            raise ValueError("ALFWorld episode has already ended")
        validate_actions([command])
        self.state, _, done = self.env.step(command)
        self.actions.append(command)
        self.done = done or len(self.actions) >= LIMIT


def _send_report(report):
    # The supervisor reads one JSON line before sending the next command.
    sys.stdout.buffer.write(json.dumps(report).encode("utf-8") + b"\n")
    sys.stdout.flush()


def serve(episode, token, control):
    # Only the supervisor can seal the transcript. The tool accepts one action per request.
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        _send_report(dict(port=server.getsockname()[1], initial=episode.observe()))
        while True:
            connection, _ = server.accept()
            with connection:
                connection.settimeout(5)
                with connection.makefile("rb") as handle:
                    message = json.loads(handle.readline(8192))
                if message.get("token") == control:
                    return dict(actions=episode.actions)
                if message.get("token") != token:
                    continue
                if not episode.done:
                    episode.step(message["action"])
                connection.sendall(json.dumps(episode.observe()).encode() + b"\n")


def main():
    request = json.load(sys.stdin)
    episode = Episode(request["game"])
    try:
        if "actions" in request:
            for action in validate_actions(request["actions"]):
                episode.step(action)
            result = dict(won=episode.state["won"], steps=len(episode.actions))
        else:
            result = serve(episode, request["token"], request["control"])
    finally:
        episode.env.close()
    _send_report(result)


if __name__ == "__main__":
    main()
