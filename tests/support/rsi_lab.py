# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Load the RSI Lab plugin under a test-specific module name."""

import hashlib
import importlib.util
import json
import os
import shutil
import sys

import pytest

from tests.support.paths import PROJECT

PLUGIN = PROJECT / "plugins/rsi-lab"


class RecordBuilder:
    def __init__(self, directory):
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        self.sequence = 0

    def fact(self, kind, **fields):
        self.sequence += 1
        event = dict(
            run_id="experiment",
            record_id=f"record-{self.sequence}",
            kind=kind,
            occurred_at=f"2026-11-17T10:00:{self.sequence % 60:02d}+00:00",
            **fields,
        )
        with (self.directory / "archive.jsonl").open("a") as handle:
            handle.write(json.dumps(dict(sequence=self.sequence, event=event)) + "\n")
        return event

    def reference(self, value, path=None):
        data = json.dumps(value).encode()
        path = path or f"runtime/{hashlib.sha256(data).hexdigest()}.json"
        target = self.directory / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return dict(path=path, sha256=hashlib.sha256(data).hexdigest())

    def runtime(self, key, value):
        return self.fact("runtime_recorded", metadata=dict(key=key), artifacts=[self.reference(value)])

    def observe(self, identity, kind, **fields):
        target = self.directory / "observability/events-00000000.jsonl"
        target.parent.mkdir(exist_ok=True)
        with target.open("a") as handle:
            handle.write(
                json.dumps(
                    dict(
                        run_id="experiment",
                        record_id=identity,
                        kind=kind,
                        occurred_at="2026-11-17T11:00:00+00:00",
                        **fields,
                    )
                )
                + "\n"
            )

    def call(self, name, terminal=False):
        self.runtime(f"call:{name}:identity", dict(stage="diagnose", role="diagnose"))
        self.runtime(f"call:{name}:attempt", dict(attempt_id="attempt-1"))
        self.runtime(f"{name}:start:0", dict(execution_id=f"worker-{name}", started_at=1))
        if terminal:
            self.runtime(f"call:{name}:terminal", dict(status="completed", value="A result"))
            self.fact(
                "call_result",
                call_id=name,
                attempt_id="attempt-1",
                status="completed",
                metadata=dict(stage="diagnose"),
            )


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def lab(tmp_path, monkeypatch):
    api = load("lab_api_test", PLUGIN / "tools/rsi_lab_api.py")
    module_name = f"{api.CORE_MODULE_NAME}_{hashlib.sha256(os.fsencode(tmp_path)).hexdigest()}"
    monkeypatch.setattr(api, "CORE_MODULE_NAME", module_name)
    core = api.load_core()
    for part in ("corsi", "examples"):
        (tmp_path / part).mkdir(parents=True)
    monkeypatch.setattr(core, "_container_index", lambda root: {})
    monkeypatch.setattr(core, "_docker_bin", lambda: None)
    try:
        yield api, core, tmp_path
    finally:
        sys.modules.pop(module_name, None)


def write_json_fixture(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


@pytest.fixture
def external(tmp_path, monkeypatch):
    tools = PROJECT / "plugins/rsi-lab/tools"
    spec = importlib.util.spec_from_file_location("external_run_api", tools / "rsi_lab_api.py")
    api = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(api)
    core = api.load_core()
    core._PROCESSES.clear()
    core._PIPELINES.clear()
    core._STOPPING.clear()
    core._CONTAINER_CACHE.clear()
    core._OVERVIEW_CACHE.clear()
    root = tmp_path / "platform"
    for part in ("corsi", "examples"):
        (root / part).mkdir(parents=True)
    source = tmp_path / "archive"
    (source / "runtime").mkdir(parents=True)
    identity = dict(run_id="external-run", config=dict(loop=dict(max_attempts=7)))
    data = json.dumps(identity).encode()
    relative = "runtime/" + hashlib.sha256(b"recipe:identity").hexdigest() + ".json"
    (source / relative).write_bytes(data)
    event = dict(
        run_id="external-run",
        record_id="identity",
        kind="runtime_recorded",
        occurred_at="2026-11-23T08:00:00+00:00",
        metadata=dict(key="recipe:identity"),
        artifacts=[dict(path=relative, sha256=hashlib.sha256(data).hexdigest())],
    )
    (source / "archive.jsonl").write_text(json.dumps(dict(sequence=1, event=event)) + "\n")
    containers = {
        "a" * 64: dict(
            Id="a" * 64,
            Name="/outside-lab",
            State=dict(Running=True, Status="running"),
            Config=dict(Image="offline-image", Cmd=["sleep", "600"]),
            Mounts=[],
        )
    }
    inspected_names = []

    def inspect(names):
        inspected_names.append(list(names))
        return [item for item in containers.values() if item["Id"] in names or item["Name"].lstrip("/") in names]

    def copy(descriptor, target):
        shutil.copytree(source, target, dirs_exist_ok=True)
        return dict(success=True)

    monkeypatch.setattr(core, "_docker_bin", lambda: "docker")
    monkeypatch.setattr(core, "_inspect_controlled", inspect)
    monkeypatch.setattr(core, "_copy_container_run", copy)
    monkeypatch.setattr(core, "list_containers", lambda **kwargs: [])
    monkeypatch.setattr(core, "_volume_descriptors", lambda *args: [])

    def call(route="/api/adopt", method="POST", **values):
        return api.dispatch(method, route, body=dict(root=str(root), **values))

    return core, root, source, containers, inspected_names, call
