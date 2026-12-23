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

from engine import RULES_VERSION, Kitchen, validate_action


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
                "--max-old-space-size=128",
                "--stack-size=1024",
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
        return self.call_json(json.dumps(request, ensure_ascii=True), timeout)

    def call_json(self, request, timeout=3):
        if self.closed:
            return {"error": "policy_retired"}
        try:
            self.process.stdin.write(request + "\n")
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
    arena = Kitchen(request["seed"])
    output = Path(request["output"])
    output.mkdir(parents=True, exist_ok=True)
    capture = request.get("capture", "training")
    recording = capture != "result"
    training = capture == "training"
    controllers, frames = [], [arena.frame()] if recording else []
    events = list(arena.events)
    trace = output / "training.jsonl"
    action_schema = json.loads(Path(__file__).with_name("action.schema.json").read_bytes())
    action_space = dict(
        type="structured",
        output_schema=dict(type="object", required=["action"], properties={"action": action_schema}),
    )
    try:
        for seat, player in enumerate(roster):
            host = Controller(node)
            controllers.append(host)
            reply = host.call(
                dict(
                    source=player["source"],
                    action_space=action_space,
                    seed=(arena.seed + 1) * 65537 + seat,
                )
            )
            if reply.get("ready") is not True:
                arena.lock(seat, reply.get("error", "initialization_failed"))
        with (trace if training else Path(os.devnull)).open("w", encoding="utf-8", buffering=1024 * 1024) as log:
            header = (
                json.dumps(
                    dict(
                        type="metadata", rules_version=RULES_VERSION, seed=arena.seed, roster=[p["id"] for p in roster]
                    )
                )
                + "\n"
            )
            log.write(header)
            trace_bytes = len(header)  # ensure_ascii JSON: character count equals UTF-8 byte count.
            count = 0
            while not arena.reason and arena.tick < request.get("practice_ticks", 6300):
                # Freeze once before any calls. Each JS seat still receives an
                # independent JSON parse; Python's common snapshot stays read-only.
                frozen = arena.observation_view(0)
                common = {key: value for key, value in frozen.items() if key not in ("seat", "me")}
                prefix = json.dumps(common, ensure_ascii=True, separators=(",", ":"))[:-1]
                observations = {
                    seat: prefix
                    + ',"seat":'
                    + str(seat)
                    + ',"me":'
                    + json.dumps(frozen["chefs"][seat], ensure_ascii=True, separators=(",", ":"))
                    + "}"
                    for seat in range(4)
                    if not arena.faults[seat]
                }
                actions = {}
                for seat, observation in observations.items():
                    reply = controllers[seat].call_json('{"observation":' + observation + "}")
                    error = reply.get("error")
                    if not error and not validate_action(reply.get("action")):
                        error = "invalid_action"
                    if error:
                        arena.lock(seat, error)
                        controllers[seat].close()
                    actions[seat] = {} if error else reply.get("action", {})
                    # Reuse the exact observation sent to this seat. Keeping all
                    # records does not require re-encoding the world per seat.
                    if training:
                        fields = json.dumps(
                            dict(action=None if error else actions[seat], applied_action=actions[seat], fault=error),
                            ensure_ascii=True,
                            separators=(",", ":"),
                        )
                        line = (
                            '{"type":"decision","tick":'
                            + str(arena.tick)
                            + ',"seat":'
                            + str(seat)
                            + ',"observation":'
                            + observation
                            + ","
                            + fields[1:]
                            + "\n"
                        )
                        log.write(line)
                    trace_bytes += len(line) if training else 0
                    count += 1
                    if count > 25200 or trace_bytes > 1024**3:
                        raise RuntimeError("Whole-match trace budget exceeded")
                arena.advance(actions)
                events.extend(arena.events)
                if recording and (arena.tick % 5 == 0 or arena.reason):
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
            reason=arena.reason or "practice_limit",
            duration_ticks=arena.tick,
            roster=[dict(id=p["id"], source_sha256=hashlib.sha256(p["source"].encode()).hexdigest()) for p in roster],
            standings=standings,
            frames=frames,
            events=events,
            practice_ticks=request.get("practice_ticks"),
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
