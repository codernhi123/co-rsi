# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared Worker request binding, Scope writeback and operation budgets."""

import asyncio
import base64
import json
import struct

import pytest

from corsi.adapters.worker.client import AgentClient


@pytest.mark.parametrize("defect", [None, "cleanup"])
def test_worker_delivers_only_verified_workspace(monkeypatch, defect):
    requests = []
    monkeypatch.setenv("MODEL_NAME", "worker-fixture")
    monkeypatch.setenv("CORSI_WORKER_PARENT", "current-parent")

    class Broker:
        @staticmethod
        def execute(request, *, cancelled):
            requests.append(request)
            payload = json.loads(base64.b64decode(request["files"]["corsi-task-request.json"]))
            assert payload["worker_operation"] == "edit"
            assert payload["worker_scope"]["readonly_globs"] == ["readonly.txt"]
            assert request["result_paths"] == ["workspace"]
            assert payload["max_turns"] == payload["max_calls"] == 3
            message = json.dumps(dict(output="updated", steps=[], error=None)).encode()
            stdout = struct.pack(">BxxxI", 1, len(message)) + message
            result = dict(
                exit_code=0,
                timed_out=defect == "timeout",
                logs=base64.b64encode(b"\x01" if defect == "truncated" else stdout).decode(),
                files={"workspace/editable.txt": "YWZ0ZXI=", "workspace/readonly.txt": "a2VwdA=="},
                audit={
                    "corsi-gateway-audit.json": base64.b64encode(
                        json.dumps(dict(records=[], violations=[])).encode()
                    ).decode()
                },
            )
            if defect == "readonly":
                del result["files"]["workspace/readonly.txt"]
            return dict(
                run_id=request["run_id"],
                task_id=request["task_id"],
                execution_id="different-parent-binding" if defect == "parent" else request["execution_id"],
                image_id="image",
                resources={"task": "task"},
                cleanup_confirmed=defect != "cleanup",
                result=result,
            )

    monkeypatch.setattr("corsi.adapters.shared.broker_task.client_from_environment", Broker)
    worker = AgentClient(container_image="worker:test", max_turns=1, edit_max_turns=3)
    before = {"editable.txt": b"before", "readonly.txt": b"kept"}
    result = asyncio.run(
        worker.invoke(
            operation="edit",
            instruction="Example",
            files=before,
            editable=["editable.txt"],
            scope=dict(editable_globs=["editable.txt"], readonly_globs=["readonly.txt"], no_access_globs=[]),
        )
    )
    assert len(requests) == 1
    if defect is None:
        assert result["error"] is None
        assert result["files"] == {"editable.txt": b"after", "readonly.txt": b"kept"}
        assert result["sandbox"]["parent"] == "current-parent"
        assert result["records"][0]["committed"]
    else:
        assert result["error"]
        assert result["files"] == {}
    assert before["editable.txt"] == b"before"


def test_container_dispatch_and_broker_share_operation_budgets(monkeypatch):
    from corsi.application.broker_environment import requirements

    options = dict(
        backend="liteagent",
        container_image="worker:test",
        operations=["ask", "edit"],
        max_turns=1,
        timeout=90,
        edit_max_turns=30,
        edit_timeout=1200,
    )
    monkeypatch.setenv("MODEL_NAME", "worker-fixture")
    dispatched = []

    async def run_task(worker, source, instruction, context, **kwargs):
        dispatched.append((worker.max_turns, worker.timeout))
        from corsi.substrate.metering.external_usage import UsageStats

        return "ok", [], UsageStats(), None

    monkeypatch.setattr("corsi.adapters.worker.container.run_task", run_task)
    client = AgentClient(**options)
    asyncio.run(client.invoke(instruction="Example"))
    asyncio.run(client.invoke(operation="edit", instruction="Example", files={}, editable=["prompt.md"]))
    config = dict(
        worker=dict(
            client=dict(
                module=AgentClient.__module__,
                name=AgentClient.__name__,
                config=options,
            )
        )
    )
    requested = [(item["max_turns"], item["timeout"]) for item, _ in requirements(config)]
    assert dispatched == requested == [(1, 90), (30, 1200)]
    disabled = AgentClient(container_image="worker:test", operations=["ask"])
    with pytest.raises(ValueError, match="operation 'edit' is unavailable"):
        asyncio.run(disabled.invoke(operation="edit", instruction="Example"))


def test_jiuwen_worker_reference_uses_same_default_container(tmp_path, monkeypatch):
    from corsi.adapters.worker.container import ContainerWorker
    from corsi.application.broker_environment import requirements
    from corsi.kernel.recipe import ComponentCheck
    from corsi.substrate.metering.external_usage import UsageStats

    reference = dict(
        module=AgentClient.__module__,
        name="AgentClient",
        config=dict(
            backend="jiuwenswarm",
            max_turns=3,
        ),
    )
    normalized = dict(worker=dict(client=reference))
    config = ComponentCheck().check(reference, "client", tmp_path)["config"]
    assert config["worker_execution"] == "broker"
    assert config["container_image"] == "corsi-jiuwenswarm:latest"
    assert [(item["max_turns"], item["container_image"]) for item, _ in requirements(normalized)] == [
        (3, config["container_image"]),
        (3, config["container_image"]),
    ]

    dispatched = []

    async def run_task(worker, source, instruction, context, **kwargs):
        assert isinstance(worker, ContainerWorker)
        dispatched.append(kwargs["worker_operation"])
        (source / "prompt.md").write_text("after")
        return "ok", [], UsageStats(), None

    monkeypatch.setenv("MODEL_NAME", "worker-fixture")
    monkeypatch.setattr("corsi.adapters.worker.container.run_task", run_task)
    result = asyncio.run(
        AgentClient(**config).invoke(
            operation="edit",
            instruction="Edit the file",
            files={"prompt.md": b"before"},
            editable=["prompt.md"],
        )
    )
    assert dispatched == ["edit"]
    assert result["files"] == {"prompt.md": b"after"}


@pytest.mark.parametrize("limit", [None, "workspace"])
def test_project_worker_scope_and_writeback(tmp_path, monkeypatch, limit):
    from corsi.adapters.shared import broker_task as bridge
    from corsi.adapters.shared.task_entry import prepare_task
    from corsi.substrate.sandbox.payload import decode_files

    monkeypatch.setenv("MODEL_NAME", "worker-fixture")
    manifest = "project/package-lock.json"
    neighboring = "project/package.json"
    added = "project/scripts/new.mjs"
    parent = {manifest: b"baseline", neighboring: b"fixed", "project/unrelated.txt": b"hidden"}
    editable = [manifest, added]
    readonly = [neighboring]
    if limit == "file request":
        monkeypatch.setattr(bridge, "MAX_INLINE_FILES", 2)
        editable, readonly = ["project/**"], []
    elif limit == "workspace":
        monkeypatch.setattr(bridge, "MAX_INLINE_BYTES", 20)
        parent[manifest] = b"x" * 21
    elif limit == "serialized Task":
        monkeypatch.setattr(bridge, "MAX_INLINE_BYTES", 1024)
        parent[manifest] = b"x" * 900

    dispatches = []

    class Broker:
        @staticmethod
        def execute(request, *, cancelled):
            dispatches.append(request)
            with prepare_task(
                json.loads(decode_files(request["files"])["corsi-task-request.json"]),
                export_root=tmp_path,
            ) as (_, _, _, workspace, _, _):
                assert not (workspace / "project/unrelated.txt").exists()
                assert (workspace / neighboring).read_bytes() == b"fixed"
                assert (workspace / manifest).read_bytes() == b"baseline"
                (workspace / manifest).write_bytes(b"edited")
                new_file = workspace / added
                new_file.parent.mkdir()
                new_file.write_bytes(b"new")
                export = {
                    f"workspace/{path.relative_to(workspace).as_posix()}": base64.b64encode(path.read_bytes()).decode()
                    for path in workspace.rglob("*")
                    if path.is_file()
                }
            message = json.dumps(dict(output="updated", steps=[], error=None)).encode()
            result = dict(
                exit_code=0,
                timed_out=False,
                files=export,
                logs=base64.b64encode(struct.pack(">BxxxI", 1, len(message)) + message).decode(),
                audit={"corsi-gateway-audit.json": base64.b64encode(b'{"records":[],"violations":[]}').decode()},
            )
            return dict(
                **{key: request[key] for key in ("run_id", "task_id", "execution_id")},
                image_id="image",
                resources={"task": "task"},
                cleanup_confirmed=True,
                result=result,
            )

    monkeypatch.setattr(bridge, "client_from_environment", Broker)
    visible = parent if limit == "file request" else {name: parent[name] for name in (manifest, neighboring)}
    result = asyncio.run(
        AgentClient(container_image="worker:test").invoke(
            operation="edit",
            instruction="Edit project manifest",
            files=visible,
            editable=editable,
            scope=dict(editable_globs=editable, readonly_globs=readonly, no_access_globs=[]),
        )
    )
    if limit:
        assert not dispatches
        assert result["error"]
        assert limit in result["records"][0]["error"]
        assert "Narrow editable and readonly Scope" in result["records"][0]["error"]
        assert result["files"] == {}
        assert not result["records"][0]["committed"]
    else:
        assert len(dispatches) == 1
        assert result["error"] is None
        assert result["files"] == {manifest: b"edited", neighboring: b"fixed", added: b"new"}
        assert result["records"][0]["written_paths"] == sorted([manifest, added])
        assert result["records"][0]["committed"]
        assert parent[manifest] == b"baseline"
