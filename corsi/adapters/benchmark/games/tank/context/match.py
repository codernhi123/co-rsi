"""Bounded local JS seats; stdout contains one complete match result only."""

import hashlib
import json
import os
import queue
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from engine import RULES_VERSION, Arena


def node_executable():
    executable = shutil.which("node")
    if executable is None:
        raise FileNotFoundError(2, os.strerror(2), "node")
    return os.path.abspath(executable)


class Controller:
    def __init__(self, node=None):
        host = Path(__file__).with_name("policy-host.mjs").resolve()
        env = {k: os.environ[k] for k in ("SystemRoot", "PATH") if k in os.environ}
        self.process = subprocess.Popen(
            [
                node or node_executable(),
                "--experimental-vm-modules",
                "--permission",
                "--allow-fs-read=" + str(host),
                "--max-old-space-size=64",
                str(host),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            env=env,
        )
        self.replies = queue.Queue(maxsize=2)

        def reader():
            try:
                while True:
                    line = self.process.stdout.readline(128 * 1024)
                    self.replies.put(line)
                    if not line:
                        break
            except (OSError, ValueError):
                pass

        self.thread = threading.Thread(target=reader, daemon=True)
        self.thread.start()
        self.closed = False

    def call(self, request, timeout=3):
        if self.closed:
            return {"error": "policy_retired"}
        try:
            self.process.stdin.write(json.dumps(request, ensure_ascii=True) + "\n")
            self.process.stdin.flush()
            line = self.replies.get(timeout=timeout)
            value = json.loads(line)
            if not isinstance(value, dict):
                raise ValueError("Invalid host reply")
            return value
        except (OSError, ValueError, queue.Empty):
            # A timed out host can never supply a late reply to another decision.
            self.close()
            return {"error": "policy_host_failed"}

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=5)
        for stream in (self.process.stdin, self.process.stdout):
            stream.close()
        self.thread.join(timeout=1)


def run_match(request):
    node = node_executable()
    version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=5, check=True).stdout.strip()
    parts = version.lstrip("v").split(".")
    major = int(parts[0]) if parts[0].isdigit() else 0
    if major < 22 or (major == 22 and int(parts[1]) < 13):
        raise RuntimeError("Node >=22.13 with --permission is required")
    roster = request["roster"]
    roster_error = "Expected four unique policy sources"
    if not isinstance(roster, list) or len(roster) != 4:
        raise ValueError(roster_error)
    for player in roster:
        if (
            not isinstance(player, dict)
            or not isinstance(player.get("id"), str)
            or not isinstance(player.get("source"), str)
        ):
            raise ValueError(roster_error)
    if len({p["id"] for p in roster}) != 4:
        raise ValueError(roster_error)
    arena = Arena(request["seed"], **request.get("rules", {}))
    output = Path(request["output"])
    output.mkdir(parents=True, exist_ok=True)
    capture = request.get("capture", "training")
    recording = capture != "result"
    training = capture == "training"
    controllers, frames = [], [arena.frame()] if recording else []
    trace = output / "training.jsonl"
    try:
        for seat, player in enumerate(roster):
            host = Controller(node)
            controllers.append(host)
            reply = host.call(
                dict(
                    source=player["source"],
                    action_space=json.loads((Path(__file__).with_name("game.json")).read_text())["action_space"],
                    seed=(arena.seed + 1) * 65537 + seat,
                )
            )
            if reply.get("ready") is not True:
                arena.lock(seat, reply.get("error", "initialization_failed"))
        with (trace if training else Path(os.devnull)).open("w", encoding="utf-8") as log:
            log.write(
                json.dumps(
                    dict(
                        type="metadata", rules_version=RULES_VERSION, seed=arena.seed, roster=[p["id"] for p in roster]
                    )
                )
                + "\n"
            )
            count = 0
            while not arena.reason:
                observations = arena.begin_tick()
                actions = {}
                for seat, observation in observations.items():
                    reply = controllers[seat].call(dict(observation=observation))
                    error = reply.get("error")
                    if error:
                        arena.lock(seat, error)
                        controllers[seat].close()
                    actions[seat] = reply.get("action", {})
                    if training:
                        log.write(
                            json.dumps(
                                dict(
                                    type="decision",
                                    tick=arena.tick,
                                    seat=seat,
                                    observation=observation,
                                    action=actions[seat],
                                    fault=error,
                                )
                            )
                            + "\n"
                        )
                    count += 1
                arena.advance(actions)
                if recording and (arena.tick % 2 == 0 or arena.reason):
                    frames.append(arena.frame())
            log.write(json.dumps(dict(type="outcome", standings=arena.standings(), reason=arena.reason)) + "\n")
            log.write(json.dumps(dict(type="export_complete", decisions=count)) + "\n")
        standings = {roster[row["seat"]]["id"]: row for row in arena.standings()}
        result = dict(
            schema_version=1,
            rules_version=RULES_VERSION,
            node_version=version,
            seed=arena.seed,
            rules=request.get("rules", {}),
            complete=True,
            reason=arena.reason,
            duration_ticks=arena.tick,
            roster=[dict(id=p["id"], source_sha256=hashlib.sha256(p["source"].encode()).hexdigest()) for p in roster],
            standings=standings,
            frames=frames,
            events=arena.events,
        )
        if recording:
            (output / "replay.json").write_text(json.dumps(result), encoding="utf-8")
        return {k: v for k, v in result.items() if k not in ("frames", "events")}
    finally:
        for host in controllers:
            host.close()


def main(request_stream, result_stream):
    request = json.load(request_stream)
    result = run_match(request)
    result_stream.write(json.dumps(result) + "\n")
    result_stream.flush()


if __name__ == "__main__":
    main(sys.stdin, sys.stdout)
