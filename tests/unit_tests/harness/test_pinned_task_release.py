# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reject a mismatched frozen release through each registered Broker Task entry."""

import asyncio
import base64
import io
import json
import socket
import subprocess
from contextlib import redirect_stdout
from functools import partial
from importlib import import_module

import pytest

from corsi.adapters.shared import broker_task
from corsi.adapters.target.harness.agent import AgentTarget
from corsi.adapters.worker.client import AgentClient
from corsi.harness.registry import harness, resolve
from corsi.kernel.evaluation.evaluator import AdapterError, Task
from corsi.substrate.sandbox import task_entry
from corsi.substrate.storage.snapshot_store import FileRules, FileState, SnapshotStore, build_snapshot
from tests.support.codex_provider import provider


def dispatch_with_wrong_release(tmp_path, monkeypatch, backend, field, value, *, model_url=None):
    selected = harness(backend)
    entry = resolve(selected.container_entry)
    export_root = tmp_path / "export"
    export_root.mkdir()
    monkeypatch.setattr(
        task_entry,
        "prepare_task",
        partial(
            task_entry.prepare_task,
            task_root=tmp_path / "task",
            export_root=export_root,
            temporary_root=tmp_path,
        ),
    )
    receipts = []

    class LocalTransport:
        def execute(self, request, *, cancelled):
            assert not cancelled()
            path = tmp_path / "task-request.json"
            payload = json.loads(base64.b64decode(request["files"]["corsi-task-request.json"]))
            assert payload["runtime_identity"][field] != value
            payload["runtime_identity"][field] = value
            if model_url is not None:
                payload["config"]["base_url"] = model_url
            path.write_text(json.dumps(payload))
            monkeypatch.setenv("CORSI_TASK_REQUEST", str(path))
            output = io.StringIO()
            with redirect_stdout(output):
                entry()
            assert not path.exists()
            receipts.append(json.loads(output.getvalue()))
            raw = output.getvalue().encode()
            frame = b"\x01\x00\x00\x00" + len(raw).to_bytes(4, "big") + raw
            audit = base64.b64encode(b'{"records":[],"violations":[]}').decode()
            files = {}
            if request["result_paths"] == ["workspace"]:
                original = (export_root / "workspace/editable.txt").read_bytes()
                assert original == b"old"
                files["workspace/editable.txt"] = base64.b64encode(original).decode()
            return dict(
                run_id=request["run_id"],
                execution_id=request["execution_id"],
                task_id=request["task_id"],
                resources=dict(task="fixture-task"),
                image_id="fixture-transport-no-docker",
                cleanup_confirmed=True,
                result=dict(
                    exit_code=0,
                    timed_out=False,
                    logs=base64.b64encode(frame).decode(),
                    audit={"corsi-gateway-audit.json": audit},
                    files=files,
                ),
            )

    monkeypatch.setattr(broker_task, "client_from_environment", LocalTransport)
    monkeypatch.setenv("MODEL_NAME", "fixture-model")
    return receipts


@pytest.mark.parametrize(
    "backend,version_field,wrong_version",
    [("dsh", "version", "0.2.2-rc.5")],
)
def test_wrong_release_has_no_model_request_or_edit(tmp_path, monkeypatch, backend, version_field, wrong_version):
    runner = import_module(f"corsi.harness.{backend}.runner")

    def forbidden(*args, **kwargs):
        pytest.fail("Release rejection allowed staging, subprocess launch or a network request")

    monkeypatch.setattr(runner, "_stage", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    if backend == "dsh":
        monkeypatch.setattr(runner, "bundled_runtime", lambda: str(tmp_path / "fixture-runtime"))
    receipts = dispatch_with_wrong_release(tmp_path, monkeypatch, backend, version_field, wrong_version)
    worker = AgentClient(
        backend=backend,
        container_image="fixture:image",
        timeout=10,
        max_tokens=256,
        max_calls=2,
        model_only_network=True,
        trusted_model_gateway=True,
        upstream_stream=True,
    )
    result = asyncio.run(
        worker.invoke(
            operation="edit",
            instruction="Change editable.txt.",
            files={"editable.txt": b"old"},
            editable=["editable.txt"],
        )
    )
    (receipt,) = receipts
    assert "frozen control-plane identity" in receipt["error"]
    assert receipt["output"] == "" and receipt["steps"] == []
    assert receipt["usage"]["llm_calls"] == 0
    assert not result["files"]
    (record,) = result["records"]
    assert "frozen control-plane identity" in record["error"]
    assert record["committed"] is False and not record["written_paths"]


@pytest.mark.parametrize("field,value", [("version", "0.172.1")])
def test_codex_task_rejects_frozen_identity_for_both_roles(tmp_path, monkeypatch, field, value):
    pytest.importorskip("openai_codex")
    pytest.importorskip("codex_cli_bin")
    from corsi.harness.codex import materialize_benchmark

    options = dict(
        backend="codex",
        container_image="fixture:image",
        timeout=20,
        max_tokens=256,
        max_calls=2,
        model_only_network=True,
        trusted_model_gateway=True,
        upstream_stream=True,
    )
    source = materialize_benchmark(tmp_path / "source")
    run_dir = tmp_path / "run"
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "codex"))
    snapshot = store.save(
        build_snapshot(
            {
                path.relative_to(source).as_posix(): FileState(path.read_bytes())
                for path in source.rglob("*")
                if path.is_file()
            }
        )
    )
    target = AgentTarget(run_dir, "run", options)
    worker = AgentClient(**options)
    task = Task("question", "question", "test", {"prompt": "Report the version."})
    mismatch = "Frozen official Codex runtime identity differs from the Task image release"

    with provider([]) as (url, requests):
        receipts = dispatch_with_wrong_release(tmp_path, monkeypatch, "codex", field, value, model_url=url)
        asked = asyncio.run(worker.invoke(instruction="Report the version."))
        edited = asyncio.run(
            worker.invoke(
                operation="edit",
                instruction="Change editable.txt.",
                files={"editable.txt": b"old"},
                editable=["editable.txt"],
            )
        )
        with pytest.raises(AdapterError, match=mismatch) as failure:
            target.execute(snapshot.snapshot_id, task, timeout=20)

    assert not requests
    assert len(receipts) == 3
    for receipt in receipts:
        assert mismatch in receipt["error"] and not receipt["output"]
        assert receipt["steps"] == [] and receipt["usage"]["llm_calls"] == 0
    output = failure.value.facts["output"]
    assert output["failure_kind"] == "configuration"
    assert output["snapshot_id"] == snapshot.snapshot_id
    for result in (asked, edited):
        assert result["error"] and not result["output"] and not result["files"]
        (record,) = result["records"]
        assert mismatch in record["error"]
        assert record["committed"] is False and not record["written_paths"]
