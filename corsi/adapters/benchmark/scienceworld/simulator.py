# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""One disposable ScienceWorld JVM per episode, without a Py4J network gateway."""

import hashlib
import hmac
import json
import sys
from functools import partialmethod
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import distribution, version
from pathlib import Path

VERSIONS = {"scienceworld": "1.2.3", "py4j": "0.10.9.9", "jpype1": "1.6.0", "jdk4py": "25.0.5.1"}
JAR_SHA = "f4e1fdce0cdabe1bab7128a7e78ea820210d9db3c28d7272bcbbc3f3a1c5f0d7"
SDK_SHA = "ff149b79244663fe079738681d3b9f9ed057e2c2ee574de64069e1dda1ea89dd"
SDK_FILES = "__init__.py constants.py object_type_ids.tsv scienceworld.py tasks.json utils.py version.py".split()
LIMIT = 100
SDK_STEP_LIMIT_ATTR = "envStepLimit"  # Read by ScienceWorldEnv.step in SDK 1.2.3.
TOOL = "scienceworld_step"


def validate_actions(actions):
    if not isinstance(actions, list) or len(actions) > LIMIT:
        raise ValueError("Invalid ScienceWorld episode length")
    for action in actions:
        if not isinstance(action, str) or not action.strip():
            raise ValueError("Expected a nonempty ScienceWorld command")
        if not action.isprintable() or len(action) > 512:
            raise ValueError("Expected one printable ScienceWorld command of 1-512 characters")
    return actions


def verified_package():
    for package, expected in VERSIONS.items():
        if version(package) != expected:
            raise ValueError(f"Expected {package}=={expected}")
    root = Path(distribution("scienceworld").locate_file("scienceworld"))
    jar = root / "scienceworld.jar"
    if hashlib.sha256(jar.read_bytes()).hexdigest() != JAR_SHA:
        raise ValueError("ScienceWorld JAR digest mismatch")
    files = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in SDK_FILES}
    if hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest() != SDK_SHA:
        raise ValueError("ScienceWorld SDK digest mismatch")
    # The Scala simulator reads this table from its current directory.
    table = "object_type_ids.tsv"
    Path(table).write_bytes((root / table).read_bytes())
    return jar


def open_world():
    jar = verified_package()
    import jpype
    from jdk4py import JAVA_HOME
    from scienceworld import ScienceWorldEnv

    library = "libjvm.dylib" if sys.platform == "darwin" else "libjvm.so"
    jpype.startJVM(
        str(JAVA_HOME / "lib/server" / library),
        "-Xmx512m", "-XX:-UsePerfData", "--enable-native-access=ALL-UNNAMED",
        classpath=[str(jar)], convertStrings=True,
    )
    # Scala debugging output must not share the supervisor's JSON stream.
    sink = jpype.JClass("java.io.OutputStream").nullOutputStream()
    jpype.JClass("java.lang.System").setOut(jpype.JClass("java.io.PrintStream")(sink))

    class LocalWorld(ScienceWorldEnv):
        """Replace only the SDK's transport. Keep load, reset, step and termination rules."""

        def __init__(self):
            self.server = jpype.JClass("scienceworld.runtime.pythonapi.PythonInterface")()
            setattr(self, SDK_STEP_LIMIT_ATTR, LIMIT)

        def close(self):
            self.server = None

    return LocalWorld()


def catalog(world):
    sizes = {}
    for name in world.get_task_names():
        world.load(name, 0, "", False)
        splits = (world.get_variations_train(), world.get_variations_dev(), world.get_variations_test())
        if [item for split in splits for item in split] != list(range(world.get_max_variations(name))):
            raise ValueError("Unexpected ScienceWorld partition order or overlap")
        sizes[name] = [len(split) for split in splits]
    return sizes


def validate_view(view):
    if not isinstance(view, dict) or set(view) != {"task", "observation", "inventory", "done", "steps"}:
        raise ValueError("Unexpected ScienceWorld observation fields")
    if any(not isinstance(view.get(key), str) for key in ("task", "observation", "inventory")):
        raise ValueError("Invalid ScienceWorld observation text")
    if not view.get("task").strip() or not isinstance(view.get("done"), bool):
        raise ValueError("Invalid ScienceWorld task or completion flag")
    steps = view.get("steps")
    if type(steps) is not int or not 0 <= steps <= LIMIT:
        raise ValueError("Invalid ScienceWorld step count")
    return view


def replay_digest(report):
    """Seal state and terminal fields with the original trace retained for text auditing."""
    return hashlib.sha256(json.dumps(report, sort_keys=True, allow_nan=False).encode()).hexdigest()


class Episode:
    def __init__(self, world, game):
        self.world = world
        self.actions = []
        self.trace = hashlib.sha256()
        self.state_trace = hashlib.sha256()
        world.load(game.get("family"), game.get("variation"), "", False)
        observation, info = world.reset()
        self._record(observation, info, False)

    def _record(self, observation, info, done):
        if not isinstance(info, dict) or not isinstance(done, bool):
            raise ValueError("Invalid ScienceWorld simulator state")
        self.score = info.get("score")
        moves = info.get("moves")
        if type(self.score) is not int or not -100 <= self.score <= 100:
            raise ValueError("Invalid ScienceWorld step score")
        # JPype exposes java.lang.Integer as an int subclass. Reject bool before conversion.
        if not isinstance(moves, int) or isinstance(moves, bool) or moves < 0:
            raise ValueError("Invalid ScienceWorld move count")
        self.moves = int(moves)
        self.done = done or len(self.actions) == LIMIT
        self.view = validate_view(dict(
            task=info.get("taskDesc"), observation=observation, inventory=info.get("inv"),
            done=self.done, steps=len(self.actions),
        ))
        state = [self.actions[-1] if self.actions else None, self.view, self.score, self.moves]
        self.trace.update(json.dumps(state, sort_keys=True, allow_nan=False).encode() + b"\n")
        # Seal the native done flag as well as the framework action limit in the report.
        invariant = [state[0], self.view.get("task"), self.score, self.moves, done]
        self.state_trace.update(json.dumps(invariant, allow_nan=False).encode() + b"\n")

    def step(self, action):
        if self.done:
            raise ValueError("ScienceWorld episode has ended")
        observation, _, done, info = self.world.step(action)
        self.actions.append(action)
        self._record(observation, info, done)

    def receipt(self):
        return dict(actions=self.actions, trace=self.trace.hexdigest(), replay_sha256=replay_digest(self.report()))

    def replay(self, actions):
        for action in validate_actions(actions):
            self.step(action)
        return self.report()

    def report(self):
        return dict(
            trace=self.trace.hexdigest(), state_trace=self.state_trace.hexdigest(),
            raw_score=self.score, moves=self.moves,
            steps=len(self.actions), done=self.done,
        )


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result


def parse_call(body):
    message = json.loads(body, object_pairs_hook=_unique)
    if not isinstance(message, dict) or set(message) != {"name", "arguments"} or message.get("name") != TOOL:
        raise ValueError("Expected scienceworld_step")
    args = message.get("arguments")
    if not isinstance(args, dict) or set(args) != {"action"}:
        raise ValueError("Expected only action")
    return validate_actions([args.get("action")])[0]


def _report(payload):
    sys.stdout.buffer.write(json.dumps(payload, allow_nan=False).encode() + b"\n")
    sys.stdout.flush()


def _handler(episode, token, control):
    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        @staticmethod
        def log_message(*args):
            return None

        def reply(self, status, payload):
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def post(self):
            expected = {"/call": token, "/finish": control}.get(self.path)
            auth = self.headers.get("Authorization", "")
            if not expected or not auth.isascii() or not hmac.compare_digest(auth, "Bearer " + expected):
                self.reply(403, {"error": "Forbidden"})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 8192:
                    raise ValueError("Invalid request length")
                body = self.rfile.read(length)
                if self.path == "/finish" and body == b"{}":
                    self.server.finished = True
                    self.reply(200, {})
                    return
                if self.path != "/call" or episode.done:
                    raise ValueError("Invalid operation")
                action = parse_call(body)
            except (ValueError, RecursionError):
                self.reply(400, {"error": "Invalid request or episode already finished"})
                return
            try:
                episode.step(action)
            except Exception:
                self.server.failed = True
                self.reply(500, {"error": "ScienceWorld simulation failed"})
                return
            self.reply(200, {"output": json.dumps(episode.view)})

        do_POST = partialmethod(post)

    return Handler


def serve(episode, token, control):
    with HTTPServer(("127.0.0.1", 0), _handler(episode, token, control)) as server:
        server.finished = server.failed = False
        _report(dict(port=server.server_port, initial=episode.view))
        while not server.finished and not server.failed:
            server.handle_request()
        if server.failed:
            raise RuntimeError("ScienceWorld step failed")
        return episode.receipt()


def main():
    request = json.load(sys.stdin)
    world = open_world()
    try:
        if request == {"catalog": True}:
            _report(catalog(world))
            return
        episode = Episode(world, request.get("game"))
        if "actions" in request:
            _report(episode.replay(request.get("actions")))
        else:
            _report(serve(episode, request.get("token"), request.get("control")))
    finally:
        world.close()


if __name__ == "__main__":
    main()
