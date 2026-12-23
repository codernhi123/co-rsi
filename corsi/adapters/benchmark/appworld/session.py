# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Private, single-task AppWorld process. May run in an independent Python venv."""

import hashlib
import io
import json
import os
import secrets
import sys
import tarfile
from contextlib import redirect_stdout
from functools import partialmethod
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import version
from pathlib import Path

REQUEST_LIMIT = 65536


def extract(reference, destination, *, prefix="data"):
    payload = Path(reference["path"]).read_bytes()
    if hashlib.sha256(payload).hexdigest() != reference["sha256"]:
        raise ValueError("AppWorld environment bundle changed")
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        for member in archive.getmembers():
            parts = member.name.split("/")
            if (
                not member.isfile()
                or not member.name.startswith(prefix + "/")
                or any(p in ("", ".", "..") for p in parts)
            ):
                raise ValueError("Unsafe AppWorld environment archive")
            if "\\" in member.name or ":" in member.name:
                raise ValueError("Unsafe AppWorld environment archive")
            target = Path(destination).joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                raise ValueError("Overlapping AppWorld environment bundles")
            with archive.extractfile(member) as source:
                target.write_bytes(source.read())


def save_state(world, root, task_id):
    state_id = world.save_state("corsi-final")
    destination = Path(root) / "state.tar.gz"
    source = Path(world.output_checkpoints_directory) / state_id
    prefix = f"experiments/outputs/corsi/tasks/{task_id}/dbs"
    with tarfile.open(destination, "w:gz") as archive:
        for path in sorted(source.rglob("*")):
            if path.is_symlink():
                raise ValueError("AppWorld state links are unsupported")
            if path.is_file():
                archive.add(path, arcname=prefix + "/" + path.relative_to(source).as_posix(), recursive=False)
    return dict(state_archive="state.tar.gz", sha256=hashlib.sha256(destination.read_bytes()).hexdigest())


def handler(world, execute_token, control_token, output_chars, root=None, task_id=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def handle_post(self):
            if self.path not in ("/call", "/finish"):
                self.send_error(404)
                return
            expected = execute_token if self.path == "/call" else control_token
            if not secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + expected):
                self.send_error(403)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= REQUEST_LIMIT:
                    raise ValueError("AppWorld request exceeds byte limit")
                value = json.loads(self.rfile.read(length))
            except (ValueError, TypeError):
                if self.path == "/call":
                    payload = json.dumps({"error": "Invalid AppWorld request payload"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.server.failed = True
                self.send_error(500, "AppWorld environment operation failed")
                return
            if self.path == "/call":
                arguments = value.get("arguments") if isinstance(value, dict) else None
                valid = (
                    isinstance(value, dict)
                    and value.get("name") == "appworld_execute"
                    and isinstance(arguments, dict)
                    and arguments.keys() == {"code"}
                    and isinstance(arguments["code"], str)
                )
                if not valid:
                    payload = json.dumps({"error": "Supply a Python code string for appworld_execute"}).encode()
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                try:
                    with redirect_stdout(sys.stderr):
                        text = world.execute(arguments["code"])
                    suffix = "\n[AppWorld output truncated]" if len(text) > output_chars else ""
                    formatted = text[:output_chars] + suffix
                    payload = json.dumps({"output": formatted}, allow_nan=False).encode()
                except Exception:
                    self.server.failed = True
                    self.send_error(500, "AppWorld environment operation failed")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            try:
                with redirect_stdout(sys.stderr):
                    if value != {}:
                        raise ValueError("Finish takes no model-supplied score")
                    result = save_state(world, root, task_id)
                    self.server.finished = True
                payload = json.dumps(result, allow_nan=False).encode()
            except Exception:
                # Infrastructure errors terminate the world; Python task errors normally
                # come back as world.execute text and remain available to the Agent.
                self.server.failed = True
                self.send_error(500, "AppWorld environment operation failed")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        # BaseHTTPRequestHandler dispatches using the HTTP protocol method name.
        do_POST = partialmethod(handle_post)

    return Handler


def emit_protocol(value):
    # Stdout carries framed process messages; diagnostic output goes to stderr.
    payload = json.dumps(value, allow_nan=False).encode("utf-8") + b"\n"
    sys.stdout.buffer.write(payload)
    sys.stdout.buffer.flush()


def serve(request):
    if version("appworld") != request["version"]:
        raise ValueError("Installed AppWorld differs from the pinned evaluator version")
    from appworld import AppWorld, update_root

    directory = request["root"]
    os.environ["APPWORLD_CACHE"] = str(Path(directory) / ".cache")
    for reference in request["bundles"]:
        extract(reference, directory)
    update_root(directory)
    world = None
    try:
        with redirect_stdout(sys.stderr):
            world = AppWorld(
                task_id=request["identity"]["task_id"],
                experiment_name="corsi",
                random_seed=request["seed"],
                max_interactions=request["max_interactions"],
                max_api_calls_per_interaction=request["max_api_calls_per_interaction"],
                timeout_seconds=request["code_timeout"],
                load_ground_truth=False,
                ground_truth_mode="minimal",
                raise_on_unsafe_syntax=True,
                null_patch_unsafe_execution=True,
            )
        token = request["execute_token"]
        control = request["control_token"]
        with HTTPServer(
            ("127.0.0.1", 0),
            handler(world, token, control, request["output_chars"], directory, request["identity"]["task_id"]),
        ) as server:
            server.finished = server.failed = False
            emit_protocol(dict(endpoint=f"http://127.0.0.1:{server.server_port}"))
            while not server.finished and not server.failed:
                server.handle_request()
            if server.failed:
                raise RuntimeError("AppWorld session failed")
    finally:
        if world is not None:
            with redirect_stdout(sys.stderr):
                world.close()


def grade(request):
    if version("appworld") != request["version"]:
        raise ValueError("Installed AppWorld differs from the pinned evaluator version")
    root = request["root"]
    os.environ["APPWORLD_CACHE"] = str(Path(root) / ".cache")
    with redirect_stdout(sys.stderr):
        from appworld import update_root
        from appworld.evaluator import evaluate_task

        for reference in request["bundles"]:
            extract(reference, root)
        task_id = request["identity"]["task_id"]
        extract(request["state"], root, prefix=f"experiments/outputs/corsi/tasks/{task_id}/dbs")
        update_root(root)
        tracker = evaluate_task(task_id=task_id, experiment_name="corsi")
        report = dict(
            success=tracker.success,
            num_tests=tracker.num_tests,
            pass_count=tracker.pass_count,
            fail_count=tracker.fail_count,
        )
    emit_protocol(report)


def _main():
    request = json.loads(sys.stdin.buffer.read())
    grade(request) if request.get("operation") == "grade" else serve(request)


if __name__ == "__main__":
    _main()
