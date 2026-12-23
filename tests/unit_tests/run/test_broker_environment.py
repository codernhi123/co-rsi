# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import os

import pytest

from corsi.application.broker_environment import requirements
from corsi.application.doctor import environment_checks
from corsi.application.experiment import plan_experiment
from corsi.cli import _model_environment
from corsi.kernel.recipe import ComponentCheck, ResolvedRecipe


class DeclaredBrokerTarget:
    execution_timeout = 5

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return config

    @classmethod
    def broker_requirements(cls, config):
        if config.get("fail"):
            raise ValueError("private plugin diagnostic")
        return dict(
            container_image="fixture:latest",
            gateway_binding="fixture",
            max_calls=1,
            capabilities=config.get("capabilities", []),
        )

    @classmethod
    def from_runtime(cls, config, runtime):
        return cls()

    def execute(self, snapshot_id, task, *, timeout):
        raise AssertionError("Component preflight must not execute a Target")


def test_external_target_requirements_are_checked_component_metadata(tmp_path):
    adapter = dict(module=__name__, name="DeclaredBrokerTarget", config={})
    config = dict(target={"adapter": adapter})
    assert list(requirements(config)) == []
    info = ComponentCheck.check(adapter, "target", str(tmp_path))["implementation"]
    recipe = ResolvedRecipe(config, {"target.adapter": info})
    assert recipe.config == config
    ((options, implementation),) = list(requirements(recipe.execution_config))
    assert options["container_image"] == "fixture:latest" and options["max_calls"] == 1
    assert implementation is None

    unavailable = dict(adapter, config={"capabilities": ["responses_sse"]})
    error = ComponentCheck.check(unavailable, "target", str(tmp_path))["error"]
    assert error["path"] == "broker_requirements"
    assert "responses_sse" in error["reason"]
    failed = dict(adapter, config={"fail": True})
    error = ComponentCheck.check(failed, "target", str(tmp_path))["error"]
    assert error["reason"] == "Component check failed (ValueError)"


def test_container_jiuwen_plan_does_not_require_a_host_backend(tmp_path):
    import yaml

    from tests.support.paths import PROJECT

    cfg = yaml.safe_load((PROJECT / "examples/hello_world/recipe.yaml").read_text(encoding="utf-8"))
    cfg["target"]["backend"] = "jiuwenswarm"
    cfg["target"]["runtime"] = {
        "container_image": "corsi-jiuwenswarm:latest",
        "model_only_network": True,
        "trusted_model_gateway": True,
    }
    cfg_path = tmp_path / "jiuwenswarm.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg, sort_keys=False), encoding="utf-8")
    plan = plan_experiment(cfg_path, tmp_path / "input")
    config = plan["recipe"]
    [(options, backend)] = list(requirements(config))
    assert backend.container_entry
    assert options["container_image"] == "corsi-jiuwenswarm:latest"
    assert not options.get("environment")
    checks = environment_checks(config, planned=True, include_host=False)
    assert next(check for check in checks if check["id"] == "agent.backend")["status"] == "pass"


@pytest.mark.parametrize(
    ("workspace", "ambient_workspace"),
    [
        ("CORSI_GIT_WORKSPACE_ARTIFACTS", "CORSI_SWEBENCH_WORKSPACE_ARTIFACTS"),
        ("CORSI_SWEBENCH_WORKSPACE_ARTIFACTS", "CORSI_GIT_WORKSPACE_ARTIFACTS"),
    ],
)
def test_experiment_binds_and_restores_artifact_stores(tmp_path, monkeypatch, workspace, ambient_workspace):
    from corsi.application.broker_environment import experiment_environment, local_request
    from corsi.substrate.process.environment import child_environment
    from corsi.substrate.sandbox.git_workspace import workspace_store_environment

    source = "CORSI_SOURCE_ARTIFACTS"
    monkeypatch.delenv(workspace, raising=False)
    monkeypatch.delenv(source, raising=False)
    ambient_path = str(tmp_path / "ambient-cache")
    monkeypatch.setenv(ambient_workspace, ambient_path)
    monkeypatch.setenv("CORSI_BROKER_MAX_CALLS", "11")
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://provider.invalid")
    monkeypatch.setenv("MODEL_NAME", "fixture")
    checkout = tmp_path / "source"
    (checkout / "artifacts").mkdir(parents=True)
    cache = tmp_path / "cache"
    config = {
        "evaluation": {"benchmark": {"name": "fixture"}},
        "broker": {
            "max_calls": 24,
            "artifact_stores": {
                workspace: {"dataset_cache": "workspaces"},
                source: {"target_source": "artifacts"},
            },
        },
        "target": {"runtime": {"source_environment": str(checkout)}},
    }
    selected = [(dict(container_image="fixture:latest", max_calls=24, max_turns=24), None)]
    expected = {workspace: str(cache / "workspaces"), source: str(checkout / "artifacts")}
    for dataset_cache in (cache, tmp_path / "another-cache"):
        with experiment_environment(config, tmp_path, dataset_cache):
            child = child_environment()
            assert {name: child[name] for name in expected} == expected
            assert ambient_workspace not in child
            assert os.environ[ambient_workspace] == ambient_path
            assert not set(expected) & os.environ.keys()
            assert workspace_store_environment() == workspace
            _, _, policy = local_request(selected)
            assert policy["artifact_stores"] == expected
            assert policy["gateways"]["fixture"]["max_calls"] == 24
        assert not set(expected) & os.environ.keys()
        assert os.environ[ambient_workspace] == ambient_path
    assert not (tmp_path / "another-cache").exists()


@pytest.mark.parametrize("second_store", ["CORSI_GIT_WORKSPACE_ARTIFACTS", "CORSI_SWEBENCH_WORKSPACE_ARTIFACTS"])
def test_concurrent_experiments_keep_their_frozen_workspace(tmp_path, monkeypatch, second_store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from corsi.adapters.benchmark.swebench.workspace_source import dependency_workspace
    from corsi.application.broker_environment import experiment_environment, local_request
    from corsi.substrate.sandbox.git_workspace import LEGACY_WORKSPACE_STORE, WORKSPACE_STORE

    for name in (WORKSPACE_STORE, LEGACY_WORKSPACE_STORE):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://provider.invalid")
    monkeypatch.setenv("MODEL_NAME", "fixture")
    a_started, b_started, a_finished = Event(), Event(), Event()

    def observe(root, store, first):
        config = dict(
            evaluation=dict(benchmark=dict(name="fixture")),
            broker=dict(artifact_stores={store: dict(dataset_cache="workspace")}),
        )
        root.mkdir()
        selected = [(dict(container_image="fixture:latest", max_calls=1, max_turns=1), None)]
        if not first:
            assert a_started.wait(10)
        with experiment_environment(config, root, root):
            if first:
                a_started.set()
                assert b_started.wait(10)
            else:
                b_started.set()
                assert a_finished.wait(10)
            observed = dependency_workspace()
            _, _, policy = local_request(selected)
        if first:
            a_finished.set()
        return observed, policy["artifact_stores"]

    with ThreadPoolExecutor(2) as pool:
        left = pool.submit(observe, tmp_path / "a", WORKSPACE_STORE, True)
        right = pool.submit(observe, tmp_path / "b", second_store, False)
        for task, label, store in ((left, "a", WORKSPACE_STORE), (right, "b", second_store)):
            path = tmp_path / label / "workspace"
            assert task.result() == (path, {store: str(path)})
    assert not {WORKSPACE_STORE, LEGACY_WORKSPACE_STORE} & os.environ.keys()


def test_local_dotenv_cannot_override_docker_control_plane(tmp_path, monkeypatch):
    file = tmp_path / "model.env"
    file.write_text(
        "MODEL_NAME=file-model\nALT_API_KEY=test-key\n"
        "CORSI_BROKER_URL=http://unexpected\nDOCKER_HOST=tcp://unexpected\n"
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CORSI_MODEL_ENV_FILE", str(file))
    monkeypatch.setenv("MODEL_NAME", "exported-model")
    for name in ("ALT_API_KEY", "DOCKER_HOST", "CORSI_BROKER_URL"):
        monkeypatch.delenv(name, raising=False)

    with _model_environment("evaluate"):
        assert os.environ["MODEL_NAME"] == "exported-model"
        assert os.environ["ALT_API_KEY"] == "test-key"
        assert "CORSI_BROKER_URL" not in os.environ
        assert "DOCKER_HOST" not in os.environ
    assert "ALT_API_KEY" not in os.environ


@pytest.mark.parametrize(
    ("turns", "calls", "configured", "error"),
    [
        (11, None, None, None),
        (10, 12, "11", "max_calls requested 12; Broker allows 1 through 11"),
    ],
)
def test_searchqa_broker_budget_is_checked_before_docker(tmp_path, monkeypatch, turns, calls, configured, error):
    from corsi.application.broker_environment import gateway_policy
    from tests.support.paths import PROJECT

    config = plan_experiment(PROJECT / "examples/searchqa/recipe.yaml", tmp_path / "input", operation="evaluate")[
        "recipe"
    ]
    selected = list(requirements(config))
    options, _ = selected[0]
    options["max_turns"] = turns
    if calls is not None:
        options["max_calls"] = calls
    for key, value in (
        ("OPENAI_API_KEY", "test"),
        ("OPENAI_BASE_URL", "http://host.docker.internal:8080/v1"),
        ("MODEL_NAME", "fixture"),
    ):
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("CORSI_BROKER_MAX_CALLS", raising=False)
    if configured is not None:
        monkeypatch.setenv("CORSI_BROKER_MAX_CALLS", configured)
    if error is not None:
        with pytest.raises(ValueError, match=error):
            gateway_policy(selected)
    else:
        expected = int(configured) if configured else max(11, calls or 0)
        assert gateway_policy(selected)["gateways"]["fixture"]["max_calls"] == expected


def test_target_budget_does_not_change_worker_budget_on_shared_binding(monkeypatch):
    from corsi.application.broker_environment import gateway_policy

    for key, value in (
        ("OPENAI_API_KEY", "test"),
        ("OPENAI_BASE_URL", "http://host.docker.internal:8080/v1"),
        ("MODEL_NAME", "fixture"),
    ):
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("CORSI_BROKER_MAX_CALLS", raising=False)
    target = dict(backend="liteagent", max_turns=10, max_calls=12)
    worker = dict(worker=True, backend="liteagent", max_turns=21, timeout=60)

    for selected in ([(target, None), (worker, None)], [(worker, None), (target, None)]):
        gateway = gateway_policy(selected)["gateways"]["fixture"]
        assert gateway["max_calls"] == 12
        assert gateway["worker_max_calls"] == 21

    monkeypatch.setenv("CORSI_BROKER_MAX_CALLS", "20")
    with pytest.raises(ValueError, match="max_calls requested 21; Broker allows 1 through 20"):
        gateway_policy([(target, None), (worker, None)])


def test_local_broker_receipt_rejects_explicit_override(tmp_path, monkeypatch):
    from corsi.application.broker_environment import connection
    from tests.support.paths import PROJECT

    config = plan_experiment(PROJECT / "examples/searchqa/recipe.yaml", tmp_path / "input", operation="evaluate")[
        "recipe"
    ]
    endpoint = "http://127.0.0.1:18081"
    receipt = tmp_path / "reports/local-broker.json"
    receipt.parent.mkdir()
    receipt.write_text(f'{{"url": "{endpoint}"}}')
    secret_file = tmp_path / "auth"
    secret_file.write_text("x" * 48)
    monkeypatch.setenv("CORSI_BROKER_URL", endpoint)
    monkeypatch.setenv("CORSI_BROKER_SECRET_FILE", str(secret_file))

    def accept_any_external_broker(*args):
        return True

    monkeypatch.setattr("corsi.application.broker_environment.check_external_budgets", accept_any_external_broker)
    with pytest.raises(ValueError, match="recorded local Broker"):
        with connection(config, tmp_path, offline=True, cancelled=lambda: False):
            pytest.fail("Explicit endpoint bypassed the recorded local Broker identity")


def test_continuous_session_broker_uses_frozen_model_and_driver_budget(monkeypatch):
    from corsi.application.broker_environment import (
        gateway_policy,
        local_request,
        required_capabilities,
    )

    module = "corsi.orchestration.operator.optimize.agentic_mutator"
    name = "AgenticMutator"
    recipe = dict(orchestrator=dict(operators=dict(optimize=dict(
        module=module, name=name,
        config=dict(
            sandbox=dict(
                profile="container", image="session:test", max_artifact_bytes=768,
                model_roles={"editor": {"temperature": 0.2}},
                model_request_timeout=30, container_resources={"memory_mib": 512},
            ),
            session=dict(
                enabled=True, backend="jiuwenswarm", model="session-model",
                driver=dict(api_key_env="SESSION_KEY", base_url_env="SESSION_URL", max_turns=21),
            ),
            timeout=810,
        ),
    ))))
    selected = list(requirements(recipe))
    assert {"native_session_v1", "model_role_policy_v1"} <= required_capabilities(selected)
    assert selected[0][0]["container_resources"] == {"memory_mib": 512}
    assert selected[0][0]["model_request_timeout"] == 30
    for key in ("SESSION_KEY", "SESSION_URL", "MODEL_NAME", "CORSI_BROKER_MAX_CALLS"):
        monkeypatch.delenv(key, raising=False)
    checks = environment_checks(recipe, include_host=False)
    assert next(row for row in checks if row["id"] == "model.credentials")["status"] == "skip"
    monkeypatch.setenv("SESSION_KEY", "fixture-key")
    monkeypatch.setenv("SESSION_URL", "http://host.docker.internal:1234/v1")
    gateway = gateway_policy(selected)["gateways"]["session-model"]
    assert gateway["worker_max_calls"] == 21 and gateway["worker_timeout"] == 810
    assert gateway["model_roles"] == {"editor": {"temperature": 0.2}}
    monkeypatch.setenv("CORSI_BROKER_MAX_ARTIFACT_BYTES", "512")
    with pytest.raises(ValueError, match="max_artifact_bytes=768 exceeds Broker limit 512"):
        local_request(selected)


def test_continuous_session_model_normalizes_to_existing_gateway_identity(tmp_path):
    from corsi.orchestration.operator.optimize.agentic_mutator import (
        AgenticMutator,
    )
    from tests.unit_tests.adapters.worker.continuous_session.session_inputs import config

    raw = dict(config(tmp_path), sandbox=dict(profile="container", image="session:test"))
    omitted = AgenticMutator.normalize_config(raw, base_dir=tmp_path)
    model = raw["session"]["model"]
    assert omitted["sandbox"]["gateway_ref"] == model
    assert "gateway_ref" not in raw["sandbox"]

    raw["sandbox"]["gateway_ref"] = model
    assert AgenticMutator.normalize_config(raw, base_dir=tmp_path) == omitted
    raw["sandbox"]["gateway_ref"] = "other-model"
    with pytest.raises(ValueError, match="gateway_ref must match session.model"):
        AgenticMutator.normalize_config(raw, base_dir=tmp_path)


def test_doctor_reports_invalid_container_worker_as_structured_check(tmp_path):
    import yaml

    from tests.support.paths import PROJECT

    path = tmp_path / "invalid-worker.yaml"
    recipe = yaml.safe_load((PROJECT / "examples/tetris_group/recipe.yaml").read_bytes())
    recipe["worker"] = dict(
        provider="fixture",
        model_name="fixture",
        client=dict(
            module="corsi.adapters.worker.client",
            name="AgentClient",
            config=dict(container_image="worker:test", operations=["delete"]),
        ),
    )
    path.write_text(yaml.safe_dump(recipe))
    from corsi.application.doctor import diagnose

    result = diagnose(recipe=path, offline=True)
    broker = next(item for item in result["checks"] if item["id"] == "broker.readiness")
    assert broker["status"] == "fail"
    assert "Worker operations" in broker["remediation"]


def test_configured_artifact_limit_is_admitted_by_local_and_external_broker(monkeypatch):
    from types import SimpleNamespace

    from corsi.application.broker_environment import check_external_budgets, local_request
    from corsi.substrate.sandbox.payload import ARTIFACT_LIMIT_CAPABILITY, TRANSPORT

    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://host.docker.internal:8080/v1")
    monkeypatch.setenv("MODEL_NAME", "fixture")
    monkeypatch.setenv("CORSI_BROKER_MAX_ARTIFACT_BYTES", "1024")
    options = dict(container_image="fixture", max_turns=1, execution_artifacts={}, max_artifact_bytes=768)
    selected = [(options, None)]
    _, capabilities, policy = local_request(selected)
    assert ARTIFACT_LIMIT_CAPABILITY in capabilities
    assert policy["max_artifact_bytes"] == 1024

    health = dict(
        transport=TRANSPORT,
        capabilities=sorted(capabilities),
        gateway_max_calls={"fixture": 11},
        max_artifact_bytes=1024,
    )
    client = SimpleNamespace(health=lambda: health)
    check_external_budgets(client, selected)
    health["max_artifact_bytes"] = 512
    with pytest.raises(ValueError, match="max_artifact_bytes=768 exceeds Broker limit 512"):
        check_external_budgets(client, selected)
    health["capabilities"].remove(ARTIFACT_LIMIT_CAPABILITY)
    with pytest.raises(ValueError, match=ARTIFACT_LIMIT_CAPABILITY):
        check_external_budgets(client, selected)

    monkeypatch.setenv("CORSI_BROKER_MAX_ARTIFACT_BYTES", "512")
    with pytest.raises(ValueError, match="max_artifact_bytes=768 exceeds Broker limit 512"):
        local_request(selected)


def test_broker_capabilities_follow_harness_registry(monkeypatch):
    import base64
    import json
    import time

    from corsi.adapters.shared import broker_task
    from corsi.application.broker_environment import required_capabilities
    from corsi.harness.registry import HARNESSES

    assert "claude_messages" in required_capabilities([({"backend": "claude"}, HARNESSES["claude"])])
    assert {"messages_sse", "claude_messages"} <= required_capabilities([({"backend": "claude"}, HARNESSES["claude"])])
    liteagent_caps = required_capabilities([({"backend": "liteagent"}, HARNESSES["liteagent"])])
    assert {"liteagent_task_gateway", "independent_liteagent_call_budget"} <= liteagent_caps
    assert "jiuwenswarm_worker" in required_capabilities(
        [({"backend": "jiuwenswarm", "worker": True}, HARNESSES["jiuwenswarm"])]
    )

    seen = []

    def fake_execute(self, request, *, cancelled=None, artifact_archive=None):
        seen.append(set(self.required_capabilities))
        return {"ok": True}

    monkeypatch.setattr(broker_task.BrokerClient, "execute", fake_execute)

    def run_task(payload):
        client = broker_task.ExperimentClient("http://broker.invalid", "s" * 32)
        request = {
            "deadline": time.time() + 10,
            "files": {
                broker_task.TASK_REQUEST_NAME: base64.b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
            },
        }
        client.execute(request)
        return seen[-1]

    lite_worker = run_task({"worker_operation": "edit", "backend": "liteagent"})
    assert {"native_worker_v1", "liteagent_workspace_worker", "liteagent_task_gateway"} <= lite_worker
    assert "independent_liteagent_call_budget" not in lite_worker

    lite_default = run_task({"worker_operation": "edit"})
    assert "liteagent_task_gateway" in lite_default
    assert "liteagent_workspace_worker" not in lite_default
    assert "native_worker_v1" not in lite_default

    lite_jev = run_task({"backend": "liteagent", "jev_service": {"url": "http://jev.invalid"}})
    assert "liteagent_jev_service" in lite_jev

    jiuwen_worker = run_task({"backend": "jiuwenswarm", "worker_operation": "edit"})
    assert "jiuwenswarm_worker" in jiuwen_worker

    claude = run_task({"backend": "claude"})
    assert {"messages_sse", "claude_messages"} <= claude
