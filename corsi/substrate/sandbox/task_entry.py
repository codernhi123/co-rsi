# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read a Broker Task request, materialize its files and report its result."""

import json
import os
import sys
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.substrate.json_io import load_json_strict, write_json_record
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.sandbox.payload import TASK_REQUEST_NAME, decode_files


def read_request(parse=json.loads):
    path = Path(os.environ.get("CORSI_TASK_REQUEST", f"/tmp/{TASK_REQUEST_NAME}"))
    request = parse(path.read_bytes())
    path.unlink()
    return request


def materialize_request_files(request, destination):
    materialize_files(decode_files(request["files"]), destination)


def materialize_files(files, destination):
    destination.mkdir(exist_ok=True)
    for name, data in files.items():
        path = destination / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def write_result(answer, steps, usage, error):
    write_json_record(sys.stdout, dict(output=answer, steps=steps, usage=asdict(usage), error=error))


@contextmanager
def prepare_task(
    payload,
    *,
    preflight=None,
    task_root=Path("/task"),
    export_root=Path("/tmp/task"),
    temporary_root=Path("/tmp"),
    private_workspace=False,
):
    """Separate the transport fields and keep candidate files private to the task."""
    if not isinstance(payload, dict) or not {"question", "files"} <= payload.keys():
        raise ValueError("Invalid Harness Task payload")
    options = dict(payload)
    question = options.pop("question")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("Task prompt must be non-empty")
    files = decode_files(options.pop("files"))
    checked = preflight(options) if preflight is not None else None
    operation = options.get("worker_operation")
    if operation is not None and not private_workspace:
        working = export_root / "workspace"
        if options["worker_operation"] != "ask":
            materialize_files(files, working)
        yield options, question, working, working, None, checked
        return
    with TemporaryDirectory(prefix="corsi-harness-task-", dir=temporary_root) as temporary:
        private = Path(temporary)
        if private_workspace:
            working = export_root / "workspace" if operation == "edit" else private / "workspace"
        else:
            working = task_root
        resources = private / "source" if operation is None else working
        materialize_files(files, resources)
        working.mkdir(exist_ok=True)
        yield options, question, resources, working, private, checked


def run_prepared_task(execute, *, error_label, preflight=None, **layout):
    try:
        with prepare_task(read_request(load_json_strict), preflight=preflight, **layout) as task:
            result = execute(*task)
    except Exception as error:
        result = dict(
            output="", steps=[], usage=asdict(UsageStats()), error=f"{error_label}: {type(error).__name__}: {error}"
        )
    write_json_record(sys.stdout, result, allow_nan=False)


def run_event_task(execute):
    """Keep diagnostics on stderr and write events followed by the terminal receipt."""
    with os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8") as output:
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())

        def on_event(event):
            write_json_record(output, {"corsi_task_event": event})
            output.flush()

        with prepare_task(read_request()) as (options, question, source, working, _, _):
            write_json_record(output, execute(options, question, source, working, on_event))


def read_event_frames(output, *, event_key="corsi_task_event", archived_key=None):
    result, events = {}, []
    for line in output.splitlines():
        try:
            frame = json.loads(line)
        except ValueError:
            continue
        if not isinstance(frame, dict):
            continue
        event = frame.get(event_key, frame.get(archived_key))
        if isinstance(event, dict):
            events.append(event)
        elif isinstance(frame.get("output"), str) and isinstance(frame.get("steps"), list):
            result = frame
    return result, events
