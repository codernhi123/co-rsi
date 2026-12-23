# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Jiuwen Task payload, native entry and trusted Broker policy without models."""

import base64
import json
import subprocess
import sys

import pytest

from corsi.adapters.shared import broker_task as broker_target
from corsi.adapters.shared.experiment_broker import ExperimentBroker
from corsi.harness.jiuwenswarm import materialize_smoke
from corsi.harness.jiuwenswarm import runner as native
from corsi.substrate.sandbox.client import SandboxError
from tests.support.sandbox_broker import SECRET, Engine, request, service
from tests.unit_tests.harness.jiuwenswarm.broker_payload import llm, task_payload


@pytest.fixture
def candidate(tmp_path):
    root = tmp_path / "candidate"
    materialize_smoke(root)
    return root


def target():
    return native.JiuwenSwarmAdapter(
        llm(),
        container_image="local:test",
        model_only_network=True,
        trusted_model_gateway=True,
        upstream_stream=True,
        max_turns=1,
        max_calls=4,
        gateway_reasoning_effort="high",
    )


def broker(tmp_path, *, cls=ExperimentBroker):
    gateway = dict(llm=dict(llm(), reasoning_effort="high", max_tokens=512), max_calls=10, timeout=5)
    return cls(tmp_path, SECRET, {"model": gateway}, ["local:test"], engine=Engine())


@pytest.fixture
def captured_target_request(candidate, tmp_path, monkeypatch):
    captured = []

    class Client:
        @staticmethod
        def execute(value, **kwargs):
            captured.append(value)
            raise RuntimeError("captured")

    monkeypatch.setattr(broker_target, "client_from_environment", Client)
    (tmp_path / "answer.txt").write_text("PRIVATE_ANSWER")
    with pytest.raises(RuntimeError, match="captured"):
        target().run_task(candidate, "PUBLIC_CONTEXT_AND_QUESTION", tmp_path)
    (request,) = captured
    return request


def test_jiuwen_payload_excludes_private_data_and_host_environment(captured_target_request):
    value = captured_target_request
    task = json.loads(base64.b64decode(value["files"]["corsi-task-request.json"]))
    assert task["backend"] == "jiuwenswarm" and task["max_turns"] == 1 and task["max_calls"] == 4
    assert task["question"] == "PUBLIC_CONTEXT_AND_QUESTION" and task["deadline"] == value["deadline"]
    assert task["config"]["api_key"] == "task-local-placeholder"
    assert task["config"]["base_url"] == "http://model-egress:8080/v1"
    assert task["config"]["reasoning_effort"] == "high" and "model_api" not in task["config"]
    private_values = (
        "private-model-key",
        "private-provider.invalid",
        "PRIVATE_ANSWER",
        "source_dir",
        "python_executable",
    )
    task_request = json.dumps(value)
    assert all(text not in task_request for text in private_values)


@pytest.mark.parametrize(
    ("entries", "selected"),
    [
        (("current", "archived", "runner"), "current"),
    ],
    ids=["current-image"],
)
def test_jiuwen_task_command_runs_first_available_entry(
    captured_target_request,
    tmp_path,
    entries,
    selected,
):
    paths = {
        "current": "corsi/adapters/target/harness/jiuwenswarm.py",
        "archived": "corsi/adapters/targets/harness/jiuwenswarm.py",
        "runner": "corsi/agents/jiuwenswarm/runner.py",
    }
    for entry in entries:
        module = tmp_path / paths[entry]
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text(f"def main():\n    print({entry!r})\n", encoding="utf-8")

    command = captured_target_request["argv"][-1]
    # The staging prefix uses absolute container paths. Run the image entry
    # selection with only the package layout supplied by the test.
    assert command.startswith(broker_target.TASK_BOOTSTRAP)
    code = f"import sys\nsys.path.insert(0, {str(tmp_path)!r})\n"
    code += command.removeprefix(broker_target.TASK_BOOTSTRAP)
    result = subprocess.run(
        [sys.executable, "-IS", "-c", code],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [selected]


def test_gateway_call_cap_is_independent_of_native_turn_cap(tmp_path):
    selected = broker(tmp_path)
    payload = request()
    payload["files"] = {"corsi-task-request.json": base64.b64encode(json.dumps(task_payload()).encode()).decode()}
    observation = selected.create(payload)
    created = [body for _, path, body in selected.engine.delegate.calls if path.startswith("/containers/create")]
    gateway = json.loads(
        next(value.split("=", 1)[1] for value in created[0]["Env"] if value.startswith("CORSI_GATEWAY_CONFIG="))
    )
    assert gateway["max_calls"] == 4 and gateway["downstream_sse"] is True and gateway["upstream_stream"] is True
    assert selected.gateways["model"]["max_calls"] == 10
    assert set(observation["corsi_capabilities"]) >= {"jiuwenswarm_sse", "physical_max_calls"}
    assert selected.delete(payload["run_id"], payload["execution_id"])["cleanup_confirmed"]


@pytest.mark.parametrize("backend", ["jiuwenswarm", "liteagent"])
def test_old_broker_cannot_ignore_explicit_physical_cap_before_start(tmp_path, backend):
    class OldBroker(ExperimentBroker):
        def create(self, value):
            result = super().create(value)
            result.pop("corsi_capabilities")
            return result

    selected = broker(tmp_path, cls=OldBroker)
    payload = request()
    task = dict(task_payload(), backend=backend)
    payload["files"] = {"corsi-task-request.json": base64.b64encode(json.dumps(task).encode()).decode()}
    with service(selected) as url, pytest.raises(SandboxError, match="capabilities"):
        broker_target.ExperimentClient(url, SECRET).execute(payload)
    record = selected._load(payload["run_id"], payload["execution_id"])[1]
    calls = selected.engine.delegate.calls
    assert not any(
        method == "POST" and path == f"/containers/{record['resources']['task']}/start" for method, path, _ in calls
    )
    assert record["cleanup_confirmed"] and not selected.engine.delegate.resources


def test_task_usage_claim_cannot_replace_trusted_gateway_bill(candidate, tmp_path, monkeypatch):
    records = [
        dict(
            model="model",
            usage=dict(prompt_tokens=4, completion_tokens=2, total_tokens=6),
            error=None,
        )
        for _ in range(3)
    ]
    audit = dict(records=records, violations=[], stopped=False)
    value = dict(
        output="42",
        steps=[dict(type="model_usage", usage=dict(prompt_tokens=999))],
        usage=dict(prompt_tokens=999),
        error=None,
    )
    raw = json.dumps(value).encode()
    logs = b"\x01\x00\x00\x00" + len(raw).to_bytes(4, "big") + raw

    class Client:
        @staticmethod
        def execute(request, **kwargs):
            return dict(
                result=dict(
                    exit_code=0,
                    timed_out=False,
                    logs=base64.b64encode(logs).decode(),
                    audit={"corsi-gateway-audit.json": base64.b64encode(json.dumps(audit).encode()).decode()},
                ),
                resources=dict(task="task", gateway="gateway", network="network"),
                run_id=request["run_id"],
                image_id="sha256:fixed",
                cleanup_confirmed=True,
            )

    monkeypatch.setattr(broker_target, "client_from_environment", Client)
    output, steps, usage, error = target().run_task(candidate, "Question", tmp_path)
    assert error is None and output == "42"
    assert usage.llm_calls == 3 and usage.total_tokens == 18 and not usage.usage_unknown
    billed = [row for row in steps if row["type"] == "model_usage"]
    assert len(billed) == 3 and all(row["agent_id"] == "trusted-gateway" for row in billed)
