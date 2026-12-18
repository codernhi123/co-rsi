# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Git workspace Target and authenticated Broker handoff with a Docker substitute."""

import asyncio
import base64
import hashlib
import json
import struct
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from corsi.adapters.shared import broker_task
from corsi.adapters.targets.harness.agent import AgentTarget
from corsi.substrate.sandbox import git_workspace, task_workspace

pytestmark = pytest.mark.replay_e2e


@pytest.mark.parametrize(
    "result_kind,patch_line,export_fails,settled_event",
    [
        ("text", b"new", False, None),
        pytest.param("git_patch", "café".encode(), False, None, id="git-patch-utf8"),
        pytest.param("git_patch", b"caf\xe9", False, None, id="git-patch-latin1"),
        pytest.param("git_patch", b"new", True, None, id="git-patch-export-failure"),
        pytest.param("git_patch", b"new", False, ("workspace_stop", "turn_limit"), id="git-patch-settled-turn"),
        pytest.param("git_patch", b"new", False, ("workspace_stop", "output_limit"), id="git-patch-trusted-limit"),
    ],
)
def test_repository_target_keeps_the_broker_wire_contract(
    tmp_path, monkeypatch, result_kind, patch_line, export_fails, settled_event
):
    from corsi.agents import registry
    from corsi.contracts.benchmark import AdapterError, Task
    from corsi.contracts.models import FileState
    from corsi.substrate.evaluation.evaluator import _execution_result
    from corsi.substrate.sandbox.experiment_broker import ExperimentBroker
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
    from tests.support.sandbox_broker import SECRET, Engine, archive, service

    archive_content = b"fixture workspace"
    digest = hashlib.sha256(archive_content).hexdigest()
    receipt = dict(key=digest, sha256=digest)
    descriptor = dict(base_commit="a" * 40, artifact=receipt)
    workspace_store = tmp_path / "workspaces"
    workspace_store.mkdir()
    (workspace_store / f"{digest}.json").write_text(json.dumps(receipt))
    (workspace_store / f"{digest}.tar.gz").write_bytes(archive_content)
    monkeypatch.setenv(git_workspace.WORKSPACE_STORE, str(workspace_store))
    public_input = {"prompt": "Repair formatting."}
    spec = {"workspace": {"kind": "git"}, "result": {"kind": result_kind}}
    execution_input = {"workspace": descriptor}
    patch_path = task_workspace.PATCH_RESULT if result_kind == "git_patch" else None
    task = Task("repair", "input", "test", public_input, execution_input=execution_input)
    model = dict(api_key="test-key", base_url="https://model.invalid", model_name="model", max_tokens=32)
    expected_patch = b"--- a/file.txt\n+++ b/file.txt\n@@ -1 +1 @@\n-old\n+" + patch_line + b"\n"
    dispatches = []
    retrieved = []
    native = dict(output="patched", steps=[], error=None)
    usage = dict(prompt_tokens=7, completion_tokens=3, total_tokens=10)
    gateway_call = dict(usage=usage)
    settled_reason = settled_event[1] if settled_event is not None else None
    if settled_reason == "turn_limit":
        native["steps"].append(dict(type="workspace_stop", reason="turn_limit"))
    if export_fails or settled_reason == "output_limit":
        native.update(
            error=(
                "GitPatchExportError: TimeoutError: export timed out"
                if export_fails
                else '{"code":"RUNTIME_ERROR","message":"APIError: Incomplete model response"}'
            ),
            steps=[dict(type="jiuwen_workspace_settled", reason="pending_gateway_stop")],
        )
        gateway_call.update(
            status_code=200,
            finish_reason="length",
            error="Model generation did not complete: length",
        )

    class TaskEngine(Engine):
        def request(self, method, path, body=None, **kwargs):
            if method == "GET" and "/archive?path=" in path:
                name = unquote(path.split("?path=", 1)[1]).rsplit("/", 1)[-1]
                retrieved.append(name)
                return archive(name, expected_patch)
            if method == "GET" and "/logs?" in path:
                message = json.dumps(native).encode()
                if "-gateway/logs?" in path:
                    audit = dict(records=[gateway_call], violations=[], stopped=False)
                    message = json.dumps(dict(corsi_gateway_audit=audit)).encode() + b"\n"
                return struct.pack(">BxxxI", 1, len(message)) + message
            return super().request(method, path, body, **kwargs)

    class ObservedBroker(ExperimentBroker):
        def create(self, request):
            dispatches.append((request, set(client.required_capabilities)))
            return super().create(request)

    resolve = registry.resolve
    workspace_validator = registry.harness("jiuwenswarm").workspace_validate

    def resolve_fixture(reference):
        if reference == workspace_validator:
            return lambda *args, **kwargs: None
        return resolve(reference)

    monkeypatch.setattr(registry, "resolve", resolve_fixture)
    broker_adapter = SimpleNamespace(
        name="jiuwenswarm",
        llm_config=model,
        timeout=10,
        upstream_stream=True,
        max_calls=24,
        max_turns=2,
        container_image="fixture",
    )

    def run_task(resources, prompt, working, *, ctx):
        assert ctx["repository_workspace"] == descriptor
        return asyncio.run(broker_task.run_task(broker_adapter, resources, prompt, ctx))

    target = AgentTarget.__new__(AgentTarget)
    target.directory, target.run_id = tmp_path, "run"
    target.execution = spec
    target.config = dict(
        backend="jiuwenswarm", provider="test", max_retry_tokens=None, max_tokens=32, failure_policy="stop"
    )
    monkeypatch.setattr(target, "_model_config", lambda: model)
    monkeypatch.setattr(target, "_adapter", lambda *_: SimpleNamespace(run_task=run_task))
    store = SnapshotStore(tmp_path, FileRules(lambda _: True, "repository Target"))
    root = store.save(build_snapshot({"prompt.txt": FileState(b"Repair formatting")}))
    monkeypatch.setenv("CORSI_EXECUTION_ID", "execute")
    engine = TaskEngine()
    broker = ObservedBroker(
        tmp_path / "broker",
        SECRET,
        {"model": dict(llm=model, max_calls=24, timeout=10)},
        ["fixture"],
        engine=engine,
    )
    with service(broker) as url:
        client = broker_task.ExperimentClient(url, SECRET)
        monkeypatch.setattr(broker_task, "client_from_environment", lambda: client)
        if export_fails:
            with pytest.raises(AdapterError, match="GitPatchExportError") as failure:
                target.execute(root.snapshot_id, task, timeout=10)
            execution = failure.value.facts
        else:
            execution = target.execute(root.snapshot_id, task, timeout=10)
    result = _execution_result(execution, task, root.snapshot_id, target, spec=spec)

    assert len(dispatches) == 1
    request, capabilities = dispatches[0]
    wire = json.loads(base64.b64decode(request["files"]["corsi-task-request.json"]))
    assert "worker_operation" not in wire and "repository_workspace" not in wire
    assert request["result_paths"] == retrieved == ([patch_path] if patch_path else [])
    assert not engine.resources
    command = request["argv"][-1]
    assert "jiuwenswarm_sse" in capabilities
    assert wire["execution"] == spec and wire["execution_input"] == execution_input
    assert task_workspace.WORKSPACE_CAPABILITY in capabilities
    assert "from corsi.substrate.sandbox.task_workspace import main" in command
    assert "adapters.targets.harness.jiuwenswarm" not in command
    compile(command, "<repository Task command>", "exec")
    assert result["status"] == ("failed" if export_fails else "completed")
    if settled_event is not None:
        stops = [step for step in result["payload"]["trace"] if step["type"] == "workspace_stop"]
        assert stops == [dict(type=settled_event[0], reason=settled_reason)]
    if export_fails:
        assert "result_artifacts" not in result and "model_patch" not in result["payload"]
        assert native["steps"][0] in result["payload"]["trace"]
        assert not any(step["type"] == "workspace_stop" for step in result["payload"]["trace"])
    elif result_kind == "git_patch":
        ref = result["result_artifacts"]["git_patch"]
        assert ref in result["artifacts"]
        assert ref["sha256"] == hashlib.sha256(expected_patch).hexdigest()
        assert (tmp_path / ref["path"]).read_bytes() == expected_patch
        if patch_line == b"caf\xe9":
            assert "model_patch" not in result["payload"]
        else:
            assert result["payload"]["model_patch"] == expected_patch.decode("utf-8")
        assert "answer" not in result
    else:
        assert result["answer"] == "patched"
        assert "model_patch" not in execution["output"]
        assert "result_artifacts" not in result
    assert execution["token_usage"]["usage"] == {"input_tokens": 7, "output_tokens": 3}
