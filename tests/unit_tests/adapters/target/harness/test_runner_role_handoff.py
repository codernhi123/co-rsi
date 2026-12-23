# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Check the options projected by each registered container entry."""

from importlib import import_module

import pytest

from corsi.harness.registry import harness, resolve


@pytest.mark.parametrize("backend", ["dsh", "pi", "claude"])
def test_registered_task_hands_backend_inputs_to_runner(backend, tmp_path, monkeypatch):
    entry = resolve(harness(backend).container_entry)
    adapter = import_module(entry.__module__)
    captured = []

    def record(question, source, working, private, **options):
        captured.append((question, source, working, private, options))
        return {"output": "result"}

    async def record_async(*args, **options):
        return record(*args, **options)

    monkeypatch.setattr(adapter, "run_task", record if backend == "dsh" else record_async)
    source, working, private = (tmp_path / name for name in ("source", "work", "private"))
    llm = {"model_name": "fixture"}
    expected = {"version": "fixture"}
    artifact = {"sha256": "fixture"}
    request = dict(
        config=llm, runtime_identity=expected, timeout=20, source_artifact=artifact, deadline=123, max_calls=5
    )

    def run_registered(entry, **options):
        outputs = []

        def prepare(execute, **layout):
            assert layout["private_workspace"] is True
            outputs.append(execute(options, "prompt", source, working, private, None))

        monkeypatch.setattr(adapter, "run_prepared_task", prepare)
        entry()
        return outputs[0]

    for operation in (None, "ask", "edit"):
        assert run_registered(entry, **request, worker_operation=operation) == {"output": "result"}
        target = source if operation is None else None
        options = dict(llm=llm, expected=expected, timeout=20, tools_enabled=operation != "ask")
        if backend != "claude":
            options["artifact"] = None
        assert captured.pop() == ("prompt", target, working, private, options)

    error = run_registered(entry, **request, worker_operation="invalid")
    assert error["error"].startswith("Unsupported ") and error["error"].endswith(" Worker operation")
    assert error["steps"] == [] and error["usage"]["usage_unknown"]
    assert not captured

    if backend in ("dsh", "pi"):
        source_entry = resolve(harness(f"{backend}-source").container_entry)
        assert run_registered(source_entry, **request) == {"output": "result"}
        assert captured.pop() == (
            "prompt",
            source,
            working,
            private,
            dict(llm=llm, expected=expected, timeout=20, tools_enabled=True, artifact=artifact),
        )
        if backend == "pi":
            error = run_registered(source_entry, **request, worker_operation="ask")
            assert error["error"] == "Pi source Task accepts Target calls only"
            assert not captured
