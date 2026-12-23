# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Isolated TextWorld entry point. No CO-RSI imports or model credentials."""

import hmac
import json
import random
import sys
from functools import partialmethod
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import version

LIMIT = 50
REQUEST_LIMIT = 8192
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


def _send_json(handler, status, payload):
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def _handler(episode, token, control):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_post(self):
            if self.path not in ("/call", "/finish"):
                self.send_error(404)
                return
            expected = token if self.path == "/call" else control
            if not hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + expected):
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= REQUEST_LIMIT:
                    raise ValueError("ALFWorld request exceeds byte limit")
                message = json.loads(self.rfile.read(length))
            except (ValueError, TypeError):
                _send_json(self, 400, {"error": "Invalid ALFWorld request payload"})
                return
            if self.path == "/finish":
                if message != {}:
                    _send_json(self, 400, {"error": "Finish takes no arguments"})
                    return
                self.server.finished = True
                _send_json(self, 200, {"actions": episode.actions})
                return
            if not isinstance(message, dict) or message.get("name") != "alfworld_step":
                _send_json(self, 400, {"error": "Unknown ALFWorld tool"})
                return
            args = message.get("arguments")
            if not isinstance(args, dict) or set(args) != {"action"}:
                _send_json(self, 400, {"error": "Supply an action only"})
                return
            try:
                action = args["action"]
                validate_actions([action])
            except ValueError as exc:
                _send_json(self, 400, {"error": str(exc)})
                return
            try:
                if not episode.done:
                    episode.step(action.strip())
                observation = episode.observe()
            except Exception:
                self.server.failed = True
                _send_json(self, 500, {"error": "ALFWorld simulator unavailable"})
                return
            _send_json(self, 200, {"output": json.dumps(observation, ensure_ascii=False)})

        do_POST = partialmethod(handle_post)

    return Handler


def serve(episode, token, control):
    # Only the supervisor holds control_token and can seal the transcript.
    with HTTPServer(("127.0.0.1", 0), _handler(episode, token, control)) as server:
        server.finished = server.failed = False
        _send_report(dict(endpoint=f"http://127.0.0.1:{server.server_port}", initial=episode.observe()))
        while not server.finished and not server.failed:
            server.handle_request()
        if server.failed:
            raise RuntimeError("ALFWorld simulator failed")
        return dict(actions=episode.actions)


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
