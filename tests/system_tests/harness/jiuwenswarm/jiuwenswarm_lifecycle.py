# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared test components for jiuwenswarm output."""

import json
import os
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from corsi.harness.jiuwenswarm import materialize_smoke
from corsi.harness.jiuwenswarm.environment import check_environment
from corsi.substrate.process.supervision import process_alive
from tests.support.replay import chat_sse_frame


@pytest.fixture(scope="module", name="native")
def native():
    directory = os.environ.get("CORSI_JIUWEN_ENVIRONMENT")
    if not directory:
        pytest.skip("Select the managed pinned Linux Jiuwen environment")
    checked = check_environment(directory)
    if not (checked["package_count"] == 268 and len(checked["source_commits"]) == 6):
        raise AssertionError
    return {key: checked[key] for key in ("source_dir", "python_executable")}


@pytest.fixture(name="candidate")
def candidate(tmp_path):
    destination = tmp_path / "candidate"
    materialize_smoke(destination)
    (destination / "agent.yaml").write_text(
        yaml.safe_dump(dict(mode="agent.work.normal", tools=[], skills=[])), encoding="utf-8"
    )
    return destination


def records(steps, event_type=None):
    selected = [step["record"] for step in steps if step.get("type") == "upstream_record"]
    return selected if event_type is None else [row for row in selected if row.get("event_type") == event_type]


def checked_lifecycle(steps):
    (lifecycle,) = [step["lifecycle"] for step in steps if step.get("type") == "process_lifecycle"]
    if not (lifecycle["scope_assigned"] and lifecycle["scope_closed"] and lifecycle["process_exited"]):
        raise AssertionError
    if not (lifecycle["cleanup_error"] is None and not process_alive(lifecycle["pid"])):
        raise AssertionError
    return lifecycle


def complete(steps):
    native_records = records(steps)
    (terminal,) = [row for row in native_records if row["type"] == "result"]
    if not (terminal["status"] == "completed" and terminal["error"] is None):
        raise AssertionError
    if not ([row["sequence"] for row in native_records] == list(range(len(native_records)))):
        raise AssertionError
    if not (checked_lifecycle(steps)["returncode"] == 0):
        raise AssertionError
    return terminal


@contextmanager
def sse_provider(script, *, pause=False, completion_tokens=2):
    calls, failures = [], []
    started, release = threading.Event(), threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):  # noqa: N802
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append(request)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()

            def send(delta, finish=None, usage=None):
                frame = chat_sse_frame(
                    delta=delta,
                    finish_reason=finish,
                    usage=usage,
                    model="local-projection",
                    response_id="local-projection",
                )
                self.wfile.write(frame.encode("utf-8"))

            try:
                if request["stream"] is not True:
                    raise AssertionError
                send(dict(role="assistant"))
                finish = "stop"
                for delta in script(request, len(calls)):
                    if delta.get("tool_calls"):
                        finish = "tool_calls"
                    send(delta)
                self.wfile.flush()
                started.set()
                if pause:
                    if not (release.wait(120)):
                        raise AssertionError("Test did not release its local SSE endpoint")
                    return
                send(
                    {},
                    finish,
                    dict(
                        prompt_tokens=4,
                        completion_tokens=completion_tokens,
                        total_tokens=4 + completion_tokens,
                    ),
                )
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as error:
                failures.append(f"{type(error).__name__}: {str(error)[:500]}")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=0.01), daemon=True)
    thread.start()
    config = dict(
        api_key="local-projection-key",
        base_url=f"http://127.0.0.1:{server.server_port}/v1",
        model_name="local-projection",
        max_tokens=16384,
    )
    try:
        yield config, calls, started
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        if not (not failures):
            raise AssertionError(failures)
