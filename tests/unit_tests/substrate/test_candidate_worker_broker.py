# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for candidate Worker artifacts, sandbox_hook, metering, and client forwarding."""

import asyncio
import base64
import json
import struct
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from corsi.adapters.shared import broker_task
from corsi.adapters.shared.candidate_artifact import candidate_worker_mounts, pack_candidate_files
from corsi.adapters.shared.experiment_broker import CAPABILITIES, ExperimentBroker
from corsi.adapters.worker.candidate_source import run_candidate_worker
from corsi.adapters.worker.client import AgentClient
from corsi.adapters.worker.container import CandidateWorkerError, ContainerWorker
from corsi.harness.registry import harness
from corsi.substrate.metering.external_agent_meter import BoundExternalAgent
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.metering.llm_meter import CallContext, UsageMeter, serialize_call_context
from corsi.substrate.sandbox.broker import Broker, validate_request
from corsi.substrate.sandbox.payload import decode_files
from tests.support.sandbox_broker import SECRET, Engine, request


def test_pack_candidate_files_and_mounts_roundtrip(tmp_path, monkeypatch):
    artifact_dir = tmp_path / "artifacts"
    files = {
        "meta_agent.py": b"def run(workspace, instruction):\n    return {'output': 'ok', 'steps': []}\n",
        "helpers/utils.py": b"VALUE = 42\n",
    }
    descriptor = pack_candidate_files(files, artifact_dir)
    assert set(descriptor) == {"key", "sha256"}
    assert len(descriptor["key"]) == 64 and len(descriptor["sha256"]) == 64
    assert (artifact_dir / f"{descriptor['key']}.tar.gz").is_file()
    assert json.loads((artifact_dir / f"{descriptor['key']}.json").read_text()) == descriptor

    # Deterministic packing produces identical descriptor and archive bytes.
    assert pack_candidate_files(dict(reversed(list(files.items()))), artifact_dir) == descriptor

    monkeypatch.setenv("CORSI_CANDIDATE_WORKER_ARTIFACTS", str(artifact_dir))
    mounts = candidate_worker_mounts(descriptor)
    assert mounts == [
        {
            "Type": "bind",
            "Source": str((artifact_dir / f"{descriptor['key']}.tar.gz").resolve()),
            "Target": "/opt/candidate-worker.tar.gz",
            "ReadOnly": True,
        }
    ]

    with pytest.raises(ValueError):
        pack_candidate_files({"../escape.py": b"x"}, artifact_dir)
    with pytest.raises(ValueError):
        pack_candidate_files({"/abs.py": b"x"}, artifact_dir)
    with pytest.raises(ValueError):
        pack_candidate_files({}, artifact_dir)


def test_broker_sandbox_hook_skips_gateway_and_cleans_up(tmp_path):
    engine = Engine()
    broker = Broker(tmp_path, SECRET, {}, ["local:test"], engine=engine)
    hook_req = dict(request(), gateway_ref="none", sandbox_hook=True)
    validate_request(hook_req)

    created = broker.create(hook_req)
    assert created["resources"] == {"task": created["resources"]["task"]}
    assert "gateway" not in created["resources"]
    assert "network" not in created["resources"]

    network_calls = [call for call in engine.calls if call[1] == "/networks/create"]
    container_creates = [
        (parse_qs(urlsplit(path).query), body)
        for _, path, body in engine.calls
        if path.startswith("/containers/create")
    ]
    assert network_calls == []
    assert len(container_creates) == 1
    query, task_body = container_creates[0]
    assert query == {"name": [created["resources"]["task"]]}
    host_config = task_body["HostConfig"]
    assert host_config["NetworkMode"] == "none"
    assert host_config["ReadonlyRootfs"] is True
    assert host_config["Tmpfs"] == {"/tmp": "rw,noexec,nosuid,nodev,size=16m"}
    assert host_config["CapDrop"] == ["ALL"]
    assert host_config["SecurityOpt"] == ["no-new-privileges"]

    broker.start("run", "execution")
    waited = broker.wait("run", "execution")
    assert waited["result"]["exit_code"] == 0
    assert json.loads(decode_files(waited["result"]["audit"])["corsi-gateway-audit.json"]) == {
        "records": [],
        "violations": [],
        "stopped": False,
    }
    deleted = broker.delete("run", "execution")
    assert deleted["cleanup_confirmed"] is True
    assert not engine.resources


def test_broker_sandbox_hook_interrupted_delete_and_validation(tmp_path):
    with pytest.raises(ValueError, match="sandbox_hook"):
        validate_request(dict(request(), sandbox_hook="yes"))

    engine = Engine()
    broker = Broker(tmp_path, SECRET, {}, ["local:test"], engine=engine)
    broker.create(dict(request(), gateway_ref="none", sandbox_hook=True))
    deleted = broker.delete("run", "execution")
    assert deleted["cleanup_confirmed"] is True
    assert broker.logs("run", "execution")["audit_missing"] is True
    assert not engine.resources


def test_experiment_broker_capabilities_mounts_and_sandbox_hook(tmp_path, monkeypatch):
    assert "candidate_worker_v1" in CAPABILITIES
    assert "sandbox_hook_v1" in CAPABILITIES
    assert harness("liteagent").source_worker_entry == "corsi.adapters.worker.candidate_source:run_candidate_worker"
    assert harness("jiuwenswarm-source").source_worker_entry == "corsi.adapters.worker.candidate_source:run_candidate_worker"

    artifact_dir = tmp_path / "artifacts"
    descriptor = pack_candidate_files({"meta_agent.py": b"def run(): return 'ok'\n"}, artifact_dir)
    monkeypatch.setenv("CORSI_CANDIDATE_WORKER_ARTIFACTS", str(artifact_dir))

    engine = Engine()
    broker = ExperimentBroker(tmp_path / "broker", SECRET, {}, ["local:test"], engine=engine)

    # sandbox_hook=True delegates directly without gateway lookup.
    hook_state = broker.create(dict(request(), gateway_ref="none", sandbox_hook=True))
    assert "candidate_worker_v1" in hook_state["corsi_capabilities"]
    assert "sandbox_hook_v1" in hook_state["corsi_capabilities"]
    assert list(hook_state["resources"]) == ["task"]
    assert broker.delete("run", "execution")["cleanup_confirmed"] is True

    # task_mounts mounts worker_source_artifact read-only.
    task_payload = {
        "backend": "liteagent",
        "worker_operation": "edit",
        "worker_source_artifact": descriptor,
    }
    mount_req = dict(
        request(),
        files={"corsi-task-request.json": base64.b64encode(json.dumps(task_payload).encode()).decode()},
    )
    mounts = broker.task_mounts(mount_req)
    assert mounts == [
        {
            "Type": "bind",
            "Source": str((artifact_dir / f"{descriptor['key']}.tar.gz").resolve()),
            "Target": "/opt/candidate-worker.tar.gz",
            "ReadOnly": True,
        }
    ]

    # ExperimentBroker.create requires worker=True when worker_source_artifact is set.
    bad_payload = {
        "backend": "liteagent",
        "config": {"model_name": "m", "max_tokens": 64, "reasoning_effort": None},
        "max_turns": 1,
        "worker_source_artifact": descriptor,
    }
    bad_req = dict(
        request(),
        gateway_ref="m",
        files={"corsi-task-request.json": base64.b64encode(json.dumps(bad_payload).encode()).decode()},
    )
    broker.gateways["m"] = {"llm": {"model_name": "m", "max_tokens": 64, "api_key": "k"}, "max_calls": 2, "timeout": 10}
    with pytest.raises(ValueError, match="Unsupported candidate source Worker"):
        broker.create(bad_req)


def test_broker_task_forwards_candidate_worker_fields(tmp_path, monkeypatch):
    artifact_dir = tmp_path / "artifacts"
    descriptor = pack_candidate_files({"coding_agent.py": b"def run(): return 'ok'\n"}, artifact_dir)
    monkeypatch.setenv("MODEL_NAME", "worker-fixture")
    stage = tmp_path / "stage"
    stage.mkdir()
    (stage / "prompt.md").write_text("before", encoding="utf-8")

    captured = {}

    class Client:
        @staticmethod
        def execute(req, *, cancelled, **kwargs):
            captured["request"] = req
            captured["kwargs"] = kwargs
            assert kwargs["worker_source_artifact"] == descriptor
            assert kwargs["worker_snapshot_id"] == "snap-cand-1"
            assert kwargs["worker_entry"] == "coding_agent.py"
            payload = json.loads(decode_files(req["files"])["corsi-task-request.json"])
            captured["payload"] = payload
            message = json.dumps(dict(output="done", steps=[], error=None)).encode()
            stdout = struct.pack(">BxxxI", 1, len(message)) + message
            return dict(
                run_id=req["run_id"],
                task_id=req["task_id"],
                execution_id=req["execution_id"],
                image_id="img",
                resources={"task": "t"},
                cleanup_confirmed=True,
                result=dict(
                    exit_code=0,
                    timed_out=False,
                    logs=base64.b64encode(stdout).decode(),
                    files={"workspace/prompt.md": base64.b64encode(b"after").decode()},
                    audit={"corsi-gateway-audit.json": base64.b64encode(b'{"records":[],"violations":[]}').decode()},
                ),
            )

    monkeypatch.setattr(broker_task, "client_from_environment", Client)
    adapter = SimpleNamespace(
        name="liteagent",
        timeout=30,
        upstream_stream=False,
        llm_config=dict(api_key="k", base_url="http://x", model_name="worker-fixture"),
        max_turns=2,
        container_image="worker:test",
    )

    with pytest.raises(ValueError, match="worker_operation='edit'"):
        asyncio.run(
            broker_task.run_task(
                adapter,
                stage,
                "edit prompt",
                dict(run_id="r1", execution_id="e1"),
                worker_operation="ask",
                worker_source_artifact=descriptor,
            )
        )

    output, steps, _, error = asyncio.run(
        broker_task.run_task(
            adapter,
            stage,
            "edit prompt",
            dict(run_id="r1", execution_id="e1"),
            worker_operation="edit",
            worker_source_artifact=descriptor,
            worker_snapshot_id="snap-cand-1",
            worker_entry="coding_agent.py",
        )
    )
    assert error is None and output == "done"
    assert (stage / "prompt.md").read_text(encoding="utf-8") == "after"
    assert captured["payload"]["worker_source_artifact"] == descriptor
    assert captured["payload"]["worker_snapshot_id"] == "snap-cand-1"
    assert captured["payload"]["worker_entry"] == "coding_agent.py"
    assert "corsi.adapters.worker.candidate_source" in captured["request"]["argv"][2]
    container_step = next(step for step in steps if step["type"] == "task_container")
    assert container_step["mounts"] == 1


def test_candidate_source_entrypoint_runs_and_catches_errors(tmp_path, monkeypatch, capsys):
    artifact_dir = tmp_path / "artifacts"
    export_root = tmp_path / "export"
    export_root.mkdir()

    # Successful execution using default meta_agent.py.
    descriptor = pack_candidate_files(
        {
            "meta_agent.py": (
                b"from pathlib import Path\n"
                b"def run(workspace, instruction, llm_config):\n"
                b"    target = Path(workspace) / 'code.py'\n"
                b"    target.write_text(target.read_text() + '# edited\\n')\n"
                b"    return {'output': f'ran:{instruction}', 'steps': []}\n"
            )
        },
        artifact_dir,
    )
    req_path = tmp_path / "req.json"
    payload = {
        "question": "improve code",
        "worker_operation": "edit",
        "worker_source_artifact": descriptor,
        "config": {"model_name": "m"},
        "files": {"code.py": base64.b64encode(b"x = 1\n").decode()},
    }
    req_path.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("CORSI_TASK_REQUEST", str(req_path))

    result = run_candidate_worker(
        artifact_path=artifact_dir / f"{descriptor['key']}.tar.gz",
        export_root=export_root,
    )
    captured_out = capsys.readouterr().out
    assert json.loads(captured_out) == result
    assert result["error"] is None and result["output"] == "ran:improve code"
    assert (export_root / "workspace" / "code.py").read_text(encoding="utf-8") == "x = 1\n# edited\n"

    # Syntax error in candidate source is caught into structured error JSON.
    bad_descriptor = pack_candidate_files({"coding_agent.py": b"def broken(:\n"}, artifact_dir)
    req_path.write_text(
        json.dumps(
            {
                "question": "fix",
                "worker_operation": "edit",
                "worker_source_artifact": bad_descriptor,
                "worker_entry": "coding_agent.py",
                "config": {},
                "files": {},
            }
        ),
        encoding="utf-8",
    )
    err_result = run_candidate_worker(
        artifact_path=artifact_dir / f"{bad_descriptor['key']}.tar.gz",
        export_root=export_root,
    )
    assert err_result["output"] == ""
    assert err_result["error"] and "SyntaxError" in err_result["error"]

    # Unknown required parameter is rejected instead of binding workspace positionally.
    bad_sig = pack_candidate_files({"meta_agent.py": b"def run(workspace, model): return model\n"}, artifact_dir)
    req_path.write_text(
        json.dumps(
            {
                "question": "fix",
                "worker_operation": "edit",
                "worker_source_artifact": bad_sig,
                "config": {},
                "files": {},
            }
        ),
        encoding="utf-8",
    )
    sig_result = run_candidate_worker(
        artifact_path=artifact_dir / f"{bad_sig['key']}.tar.gz",
        export_root=export_root,
    )
    assert sig_result["error"] and "Unsupported required parameter 'model'" in sig_result["error"]
    capsys.readouterr()

    # Non-JSON / NaN return values still produce a valid structured error JSON on stdout.
    nan_sig = pack_candidate_files(
        {"meta_agent.py": b"def run(workspace): return {'output': 'ok', 'steps': [float('nan')]}\n"},
        artifact_dir,
    )
    req_path.write_text(
        json.dumps(
            {
                "question": "fix",
                "worker_operation": "edit",
                "worker_source_artifact": nan_sig,
                "config": {},
                "files": {},
            }
        ),
        encoding="utf-8",
    )
    nan_result = run_candidate_worker(
        artifact_path=artifact_dir / f"{nan_sig['key']}.tar.gz",
        export_root=export_root,
    )
    nan_out = json.loads(capsys.readouterr().out)
    assert nan_result == nan_out
    assert nan_result["error"] and "CandidateWorkerError:" in nan_result["error"]


def test_call_context_worker_snapshot_id_metering_attribution(tmp_path):
    ctx_none = CallContext("run", "worker_usage", "optimize")
    assert "worker_snapshot_id" not in serialize_call_context(ctx_none)

    facts_none = []
    meter_none = UsageMeter("run", facts_none.append)
    meter_none.record("c1", ctx_none, {"input_tokens": 10, "output_tokens": 5}, provider="p", model="m")
    assert "worker_snapshot_id" not in facts_none[0]["context"]

    ctx_with = CallContext("run", "worker_usage", "optimize", worker_snapshot_id="cand-snap-42")
    assert serialize_call_context(ctx_with)["worker_snapshot_id"] == "cand-snap-42"

    facts_with = []
    meter_with = UsageMeter("run", facts_with.append)
    meter_with.record("c2", ctx_with, {"input_tokens": 10, "output_tokens": 5}, provider="p", model="m")
    assert facts_with[0]["context"]["worker_snapshot_id"] == "cand-snap-42"

    # BoundExternalAgent emits worker_snapshot_id in receipt & fact only when set.
    async def invoke(**kwargs):
        return {
            "agent_usage": {
                "usage": {"input_tokens": 3, "output_tokens": 2},
                "complete": True,
                "call_count": 1,
                "model": "test-model",
            }
        }

    cfg = {
        "context": serialize_call_context(CallContext("run", "worker_usage", "optimize")),
        "model": {"provider": "test", "model_name": "test-model"},
        "meter": {},
        "facts": [],
    }
    dir_plain = tmp_path / "plain"
    bound_plain = BoundExternalAgent(dir_plain, cfg, SimpleNamespace(invoke=invoke))
    asyncio.run(bound_plain.invoke(operation="edit"))
    plain_start = json.loads(next((dir_plain / "usage-starts").iterdir()).read_text())
    plain_fact = json.loads(next((dir_plain / "usage").iterdir()).read_text())
    assert "worker_snapshot_id" not in plain_start["context"]
    assert "worker_snapshot_id" not in plain_fact["context"]

    dir_attr = tmp_path / "attr"
    bound_attr = BoundExternalAgent(dir_attr, cfg, SimpleNamespace(invoke=invoke))
    asyncio.run(bound_attr.invoke(operation="edit", worker_snapshot_id="cand-snap-99"))
    attr_start = json.loads(next((dir_attr / "usage-starts").iterdir()).read_text())
    attr_fact = json.loads(next((dir_attr / "usage").iterdir()).read_text())
    assert attr_start["context"]["worker_snapshot_id"] == "cand-snap-99"
    assert attr_fact["context"]["worker_snapshot_id"] == "cand-snap-99"


def test_agent_client_forwarding_and_scope_guard(tmp_path, monkeypatch):
    assert issubclass(CandidateWorkerError, RuntimeError)
    assert CandidateWorkerError.recoverable is True

    artifact_dir = tmp_path / "artifacts"
    monkeypatch.setenv("CORSI_CANDIDATE_WORKER_ARTIFACTS", str(artifact_dir))
    monkeypatch.setenv("MODEL_NAME", "worker-fixture")

    dispatched = []

    async def fake_run_task(worker, stage, prompt, context, **kwargs):
        dispatched.append(kwargs)
        assert isinstance(worker, ContainerWorker)
        if kwargs.get("worker_entry") == "violate":
            (Path(stage) / "readonly.txt").write_text("tampered", encoding="utf-8")
        else:
            (Path(stage) / "editable.txt").write_text("after", encoding="utf-8")
        return "ok", [], UsageStats(prompt_tokens=2, completion_tokens=1, total_tokens=3, llm_calls=1), None

    monkeypatch.setattr("corsi.adapters.worker.container.run_task", fake_run_task)
    client = AgentClient(container_image="worker:test")
    source_files = {"meta_agent.py": b"def run(): return 'ok'\n"}

    res = asyncio.run(
        client.invoke(
            operation="edit",
            instruction="Edit allowed file",
            files={"editable.txt": b"before", "readonly.txt": b"kept"},
            editable=["editable.txt"],
            worker_snapshot_id="cand-snap-1",
            worker_source_files=source_files,
            worker_entry="meta_agent.py",
        )
    )
    assert res["error"] is None
    assert res["files"] == {"editable.txt": b"after", "readonly.txt": b"kept"}
    assert res["worker_snapshot_id"] == "cand-snap-1"
    assert dispatched[0]["worker_snapshot_id"] == "cand-snap-1"
    assert dispatched[0]["worker_entry"] == "meta_agent.py"
    assert set(dispatched[0]["worker_source_artifact"]) == {"key", "sha256"}

    # ScopeGuard rejects edits outside editable_globs even with candidate worker active.
    bad = asyncio.run(
        client.invoke(
            operation="edit",
            instruction="Tamper readonly",
            files={"editable.txt": b"before", "readonly.txt": b"kept"},
            editable=["editable.txt"],
            worker_snapshot_id="cand-snap-1",
            worker_source_files=source_files,
            worker_entry="violate",
        )
    )
    assert bad["error"] is not None
    assert bad["files"] == {}
    assert "outside editable scope" in bad["records"][0]["error"]

    # When worker_snapshot_id is None, result keys preserve existing behavior.
    plain = asyncio.run(
        client.invoke(
            operation="edit",
            instruction="Plain edit",
            files={"editable.txt": b"before"},
            editable=["editable.txt"],
        )
    )
    assert "worker_snapshot_id" not in plain


    # Non-ContainerWorker without candidate source support must fail fast instead of dropping or forging snapshot_id.
    class LegacyBackendWorker:
        def __init__(self):
            self.records = []

        async def aedit(self, root, instruction, permissions):
            raise AssertionError("Should reject unsupported candidate source before aedit")

    legacy_client = AgentClient(
        backend="codex",
        container_image="codex:test",
        upstream_stream=True,
        model_api="responses",
        max_calls=2,
    )
    monkeypatch.setattr("corsi.adapters.worker.client.create_worker", lambda *a, **kw: LegacyBackendWorker())
    monkeypatch.setattr(
        "corsi.adapters.worker.client.native_llm",
        lambda cfg: {"model_name": "m", "api_key": "k", "base_url": "http://x"},
    )
    with pytest.raises(ValueError, match="does not support candidate snapshot source"):
        asyncio.run(
            legacy_client.invoke(
                operation="edit",
                instruction="Edit",
                files={"editable.txt": b"before"},
                editable=["editable.txt"],
                worker_snapshot_id="cand-snap-1",
                worker_source_artifact={"key": "0" * 64, "sha256": "0" * 64},
            )
        )


def test_container_worker_raises_candidate_worker_error_and_client_checks_cap(tmp_path, monkeypatch):
    from corsi.adapters.worker.workspace.staging import ScopeSpec
    from corsi.substrate.sandbox.client import SandboxError

    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "a.py").write_text("x = 1\n", encoding="utf-8")

    async def fail_run_task(worker, stage, prompt, context, **kwargs):
        return "", [], UsageStats(usage_unknown=True), "CandidateWorkerError: ImportError: missing module"

    monkeypatch.setattr("corsi.adapters.worker.container.run_task", fail_run_task)
    cw = ContainerWorker.liteagent(
        {"api_key": "k", "base_url": "http://x", "model_name": "m"},
        {"timeout": 30, "container_image": "worker:test", "max_turns": 2},
    )
    with pytest.raises(CandidateWorkerError, match="ImportError"):
        asyncio.run(
            cw.aedit(
                checkout,
                "edit",
                ScopeSpec(["a.py"], [], []),
                worker_snapshot_id="cand-1",
                worker_source_files={"meta_agent.py": b"import nope\n"},
            )
        )

    # Non-prefixed infrastructure/container errors must remain RuntimeError even with worker_source_files.
    async def infra_fail_run_task(worker, stage, prompt, context, **kwargs):
        return "", [], UsageStats(usage_unknown=True), "Sandbox gateway connection failed"

    monkeypatch.setattr("corsi.adapters.worker.container.run_task", infra_fail_run_task)
    with pytest.raises(RuntimeError, match="gateway") as exc_info:
        asyncio.run(
            cw.aedit(
                checkout,
                "edit",
                ScopeSpec(["a.py"], [], []),
                worker_snapshot_id="cand-1",
                worker_source_files={"meta_agent.py": b"def run(): pass\n"},
            )
        )
    assert not isinstance(exc_info.value, CandidateWorkerError)

    client = broker_task.ExperimentClient("http://127.0.0.1:1", SECRET)
    task = {
        "backend": "liteagent",
        "worker_operation": "edit",
        "worker_source_artifact": {"key": "0" * 64, "sha256": "0" * 64},
    }
    req = dict(
        request(),
        files={"corsi-task-request.json": base64.b64encode(json.dumps(task).encode()).decode()},
    )
    monkeypatch.setattr(
        broker_task.BrokerClient,
        "call",
        lambda self, op, r: {"corsi_transport": broker_task.TRANSPORT, "corsi_capabilities": ["liteagent_task_gateway"]}
        if op == "create"
        else {"cleanup_confirmed": True},
    )
    with pytest.raises(SandboxError, match="lacks required Task transport capabilities"):
        client.execute(req)


def test_agent_client_and_recipe_candidate_snapshot_validation(tmp_path):
    from corsi.adapters.worker.client import AgentClient
    from corsi.contracts.interfaces import OptimizeContext
    from corsi.contracts.models import DiagnosisReport, ScopeSpec
    from corsi.kernel.recipe import RecipeError, normalize_recipe
    from corsi.orchestration.operator.optimize.native_agent import NativeOptimize
    from corsi.substrate.storage.scope_guard import ScopeGuard
    from corsi.substrate.storage.snapshot_store import CandidateDirectory

    # Static default omits source and worker_entry for backward compatibility.
    static_cfg = AgentClient.normalize_config(
        {
            "backend": "liteagent",
            "max_tokens": 1024,
            "max_turns": 2,
            "timeout": 60,
            "api_key_env": "OPENAI_API_KEY",
            "base_url_env": "OPENAI_BASE_URL",
            "model_env": "MODEL_NAME",
        },
        base_dir=tmp_path,
    )
    assert "source" not in static_cfg
    assert "worker_entry" not in static_cfg

    # Candidate snapshot mode accepts container_image + edit + worker_entry.
    self_ref_cfg = AgentClient.normalize_config(
        {
            "backend": "liteagent",
            "container_image": "corsi-corsi:latest",
            "max_tokens": 1024,
            "max_turns": 2,
            "timeout": 60,
            "api_key_env": "OPENAI_API_KEY",
            "base_url_env": "OPENAI_BASE_URL",
            "model_env": "MODEL_NAME",
            "source": "candidate_snapshot",
            "worker_entry": " coding_agent.py ",
        },
        base_dir=tmp_path,
    )
    assert self_ref_cfg["source"] == "candidate_snapshot"
    assert self_ref_cfg["worker_entry"] == "coding_agent.py"

    with pytest.raises(ValueError, match="container_image"):
        AgentClient.normalize_config(
            {
                "backend": "liteagent",
                "max_tokens": 1024,
                "max_turns": 2,
                "timeout": 60,
                "api_key_env": "OPENAI_API_KEY",
                "base_url_env": "OPENAI_BASE_URL",
                "model_env": "MODEL_NAME",
                "source": "candidate_snapshot",
            },
            base_dir=tmp_path,
        )
    with pytest.raises(ValueError, match="edit"):
        AgentClient.normalize_config(
            {
                "backend": "liteagent",
                "container_image": "corsi-corsi:latest",
                "operations": ["ask"],
                "max_tokens": 1024,
                "max_turns": 2,
                "timeout": 60,
                "api_key_env": "OPENAI_API_KEY",
                "base_url_env": "OPENAI_BASE_URL",
                "model_env": "MODEL_NAME",
                "source": "candidate_snapshot",
            },
            base_dir=tmp_path,
        )
    with pytest.raises(ValueError, match="source='candidate_snapshot'"):
        AgentClient.normalize_config(
            {
                "backend": "liteagent",
                "max_tokens": 1024,
                "max_turns": 2,
                "timeout": 60,
                "api_key_env": "OPENAI_API_KEY",
                "base_url_env": "OPENAI_BASE_URL",
                "model_env": "MODEL_NAME",
                "worker_entry": "coding_agent.py",
            },
            base_dir=tmp_path,
        )

    # Recipe cross-check rejects candidate_snapshot Worker paired with direct_llm_patch.
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "prompts").mkdir()
    (seed / "prompts" / "system.md").write_text("hi\n", encoding="utf-8")
    base_recipe = {
        "name": "self-ref-check",
        "target": {
            "source": "seed",
            "include": ["prompts/system.md"],
            "exclude": [],
            "adapter": {"module": "tests.support.recipe_components", "name": "Target"},
        },
        "worker": {
            "client": {
                "module": "corsi.adapters.worker.client",
                "name": "AgentClient",
                "config": {
                    "backend": "liteagent",
                    "container_image": "corsi-corsi:latest",
                    "max_tokens": 1024,
                    "max_turns": 2,
                    "timeout": 60,
                    "api_key_env": "OPENAI_API_KEY",
                    "base_url_env": "OPENAI_BASE_URL",
                    "model_env": "MODEL_NAME",
                    "source": "candidate_snapshot",
                    "worker_entry": "coding_agent.py",
                },
            },
            "provider": "openai-compatible",
            "model_name": "m",
        },
        "scope": {"editable": ["prompts/system.md", "coding_agent.py"], "readonly": [], "no_access": []},
        "orchestrator": {
            "use": "default",
            "operators": {
                "select": {"use": "greedy_best"},
                "rollout": {"use": "full_or_random_sampler"},
                "diagnose": {"use": "raw_passthrough"},
                "optimize": {"use": "direct_llm_patch", "config": {"objective": "Improve."}},
                "filter": {"use": "resource_guard"},
                "gate": {"use": "simple_hillclimb_gate"},
            },
        },
        "loop": {"max_attempts": 1, "stage_timeout": 30},
        "evaluation": {
            "repetitions": 1,
            "benchmark": {"module": "tests.support.recipe_components", "name": "Benchmark"},
        },
    }
    with pytest.raises(RecipeError, match="native Worker edit"):
        normalize_recipe(base_recipe, base_dir=tmp_path)

    base_recipe["orchestrator"]["operators"]["optimize"] = {
        "use": "native_agent",
        "config": {"allow_create_delete": True, "objective": "Evolve everything."},
    }
    resolved = normalize_recipe(base_recipe, base_dir=tmp_path)
    assert resolved.implementations["worker.client"]["worker_source"] == "candidate_snapshot"
    assert resolved.implementations["orchestrator.operators.optimize"]["uses_worker_edit"] is True

    # NativeOptimize with allow_create_delete creates, edits, deletes within editable scope.
    ws = tmp_path / "ws"
    (ws / "prompts").mkdir(parents=True)
    (ws / "prompts" / "system.md").write_bytes(b"v0")
    (ws / "old.py").write_bytes(b"remove")
    (ws / "readonly.md").write_bytes(b"keep")
    candidate = CandidateDirectory(
        ws,
        "parent",
        ScopeGuard(ScopeSpec(["prompts/system.md", "new.py", "old.py"], ["readonly.md"], [])),
    )

    async def fake_invoke(**kwargs):
        updated = dict(kwargs["files"])
        updated["prompts/system.md"] = b"v1"
        updated["new.py"] = b"created"
        updated.pop("old.py")
        return dict(
            output="done",
            files=updated,
            error=None,
            records=[],
            agent_usage=dict(complete=True, usage=dict(input_tokens=3, output_tokens=2), call_count=1),
        )

    scope_json = json.dumps(
        {
            "editable_globs": ["prompts/system.md", "new.py", "old.py"],
            "readonly_globs": ["readonly.md"],
            "no_access_globs": [],
        }
    )
    op = NativeOptimize(allow_create_delete=True, objective="Custom objective")
    op.optimize(
        candidate,
        DiagnosisReport("parent", "diag"),
        OptimizeContext(
            call_id="c1",
            config={"scope": scope_json},
            model=SimpleNamespace(invoke=fake_invoke),
        ),
    )
    assert candidate.read_bytes("prompts/system.md") == b"v1"
    assert candidate.read_bytes("new.py") == b"created"
    assert "old.py" not in set(candidate.list_paths())
    assert candidate.read_bytes("readonly.md") == b"keep"

    # Experiment v3 worker_selection preserves source and worker_entry into AgentClient config.
    from corsi.application.harness import worker_selection

    selected_worker = worker_selection(
        {
            "backend": "liteagent",
            "runtime": {"container_image": "corsi-corsi:latest"},
        },
        {},
        worker={
            "max_tokens": 1024,
            "max_turns": 2,
            "timeout": 60,
            "api_key_env": "OPENAI_API_KEY",
            "base_url_env": "OPENAI_BASE_URL",
            "model_env": "MODEL_NAME",
            "source": "candidate_snapshot",
            "worker_entry": "coding_agent.py",
        },
    )
    normalized_exp_worker = AgentClient.normalize_config(selected_worker, base_dir=tmp_path)
    assert normalized_exp_worker["source"] == "candidate_snapshot"
    assert normalized_exp_worker["worker_entry"] == "coding_agent.py"


