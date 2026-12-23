# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resource limits and role admission through the configured Broker entry."""

from types import SimpleNamespace

import pytest

from corsi.kernel.dispatch.broker_env import check_external_budgets, gateway_policy, required_capabilities
from corsi.kernel.evaluation.evaluator import _billing_receipt
from corsi.report.usage import explain
from corsi.substrate.metering.llm_meter import CallContext, UsageMeter
from corsi.substrate.sandbox.audit import role_totals, role_usage
from corsi.substrate.sandbox.options import deployment_resources, docker_resources, effective_resources


def environment(monkeypatch):
    for key, value in (("MODEL_NAME", "same"), ("OPENAI_API_KEY", "test"), ("OPENAI_BASE_URL", "http://fixture.invalid/v1")):
        monkeypatch.setenv(key, value)


def test_deployment_limits_reject_before_docker_and_omit_legacy_cpu(monkeypatch):
    for name in ("MAX_MEMORY_MIB", "MAX_PIDS", "MAX_CPUS"):
        monkeypatch.delenv(f"CORSI_BROKER_{name}", raising=False)
    assert docker_resources(effective_resources({}, deployment_resources())) == {
        "Memory": 2048 * 1024**2,
        "PidsLimit": 512,
    }
    for key, value in (("MAX_MEMORY_MIB", "100"), ("MAX_PIDS", "20"), ("MAX_CPUS", "0.75")):
        monkeypatch.setenv(f"CORSI_BROKER_{key}", value)
    limits = deployment_resources()
    assert docker_resources(effective_resources({}, limits)) == {
        "Memory": 100 * 1024**2,
        "PidsLimit": 20,
        "NanoCpus": 750_000_000,
    }
    with pytest.raises(ValueError, match="memory_mib=101 exceeds Broker limit 100"):
        effective_resources({"memory_mib": 101}, limits)
    with pytest.raises(ValueError, match="cpus=1 exceeds Broker limit 0.75"):
        effective_resources({"cpus": 1}, limits)


def test_named_binding_separates_same_model_and_merges_role_declarations(monkeypatch):
    environment(monkeypatch)
    default = dict(backend="liteagent", max_turns=2)
    named = dict(default, model_roles={"reviewer": dict(reasoning_effort="high")})
    assert gateway_policy([(named, None), (default, None)]) == gateway_policy([(default, None), (named, None)])
    bindings = gateway_policy(
        [
            (dict(default, gateway_binding="proposer", reasoning_effort="low"), None),
            (dict(default, gateway_binding="researcher", reasoning_effort="high"), None),
        ]
    )["gateways"]
    assert [value["llm"]["model_name"] for value in bindings.values()] == ["same", "same"]
    assert [value["llm"]["reasoning_effort"] for value in bindings.values()] == ["low", "high"]
    with pytest.raises(ValueError, match="Conflicting model policy"):
        gateway_policy([(named, None), (dict(default, model_roles={"reviewer": dict(reasoning_effort="low")}), None)])


def test_unknown_role_usage_is_persisted_without_double_counting_or_displaying_zero():
    roles = role_usage(
        [
            dict(model_role="reviewer", usage=None),
            dict(model_role="writer", usage=dict(prompt_tokens=4, completion_tokens=2)),
        ]
    )
    assert roles["reviewer"]["input_tokens"] is None
    assert not _billing_receipt({"role_usage": {"reviewer": {}}})[1]
    facts = []
    meter = UsageMeter("run", facts.append)
    meter.record(
        "call",
        CallContext("run", "worker_usage", "optimize"),
        role_totals(roles),
        provider="test",
        model="same",
        complete=False,
        role_usage=roles,
        granularity="aggregate",
        call_count=2,
    )
    usage = meter.summary()
    assert usage["known_tokens"] == 6 and usage["incomplete_usage"] == 1
    rows = explain(usage, facts, None)["model_roles"]
    assert rows[0]["role"] == "reviewer" and rows[0]["input_tokens"] is None
    assert rows[1]["role"] == "writer" and rows[1]["output_tokens"] == 2


def test_local_named_role_resolves_only_host_admitted_upstream(monkeypatch):
    import json

    environment(monkeypatch)
    options = dict(
        backend="liteagent",
        max_turns=2,
        model_roles={"reviewer": {"upstream": "review", "temperature": 0.35}},
    )
    monkeypatch.setenv(
        "CORSI_BROKER_ROLE_UPSTREAMS",
        json.dumps(
            {
                "review": dict(
                    model_env="REVIEW_MODEL",
                    base_url_env="REVIEW_URL",
                    api_key_env="REVIEW_KEY",
                )
            }
        ),
    )
    for key, value in (
        ("REVIEW_MODEL", "alternate-model"),
        ("REVIEW_URL", "http://review.invalid/v1"),
        ("REVIEW_KEY", "test"),
    ):
        monkeypatch.setenv(key, value)
    gateway = gateway_policy([(options, None)])["gateways"]["same"]
    assert gateway["llm"]["model_name"] == "same"
    assert gateway["role_upstreams"]["review"]["model_name"] == "alternate-model"
    assert gateway["model_roles"]["reviewer"] == {"upstream": "review", "temperature": 0.35}
    monkeypatch.setenv("CORSI_BROKER_ROLE_UPSTREAMS", "{}")
    with pytest.raises(ValueError, match="does not admit.*review"):
        gateway_policy([(options, None)])


def test_external_role_upstream_uses_deployment_bindings_and_sanitized_health(tmp_path, monkeypatch):
    import json

    import yaml

    from corsi.adapters.shared.experiment_broker import ExperimentBroker, configuration
    from corsi.substrate.sandbox.options import ROLE_UPSTREAM_CAPABILITY, role_options

    environment(monkeypatch)
    monkeypatch.setenv("RESEARCH_MODEL", "different")
    monkeypatch.setenv("RESEARCH_URL", "http://private-research.invalid/v1")
    monkeypatch.setenv("RESEARCH_KEY", "private-research-credential")
    roles = {"researcher": dict(upstream="research", temperature=0.55, max_tokens=16)}
    default = dict(
        api_key_env="OPENAI_API_KEY",
        base_url_env="OPENAI_BASE_URL",
        model_env="MODEL_NAME",
        max_calls=11,
        max_tokens=64,
        reasoning_effort="low",
        timeout=10,
    )
    path = tmp_path / "broker.yaml"
    path.write_text(
        yaml.safe_dump(
            dict(
                images=["fixture"],
                sandbox=dict(
                    resource_limits={"memory_mib": 1024}, max_artifact_bytes="8 * 1024", artifact_retention_seconds=60
                ),
                model_bindings={
                    "primary": dict(default, model_roles=roles),
                    "research": dict(
                        default,
                        api_key_env="RESEARCH_KEY",
                        base_url_env="RESEARCH_URL",
                        model_env="RESEARCH_MODEL",
                        max_tokens=16,
                    ),
                },
            )
        )
    )
    images, gateways, sandbox = configuration(path)
    broker = ExperimentBroker(
        tmp_path / "broker",
        "x" * 32,
        gateways,
        images,
        engine=SimpleNamespace(request=lambda *_args, **_kw: b"{}"),
        **sandbox,
    )
    health = broker.health()
    assert ROLE_UPSTREAM_CAPABILITY in health["capabilities"]
    assert health["resource_limits"] == {"memory_mib": 1024, "pids": 512}
    assert health["max_artifact_bytes"] == 8192 and broker.artifact_retention_seconds == 60
    assert "private-research" not in json.dumps(health)
    assert health["gateway_model_policy"]["primary"]["role_upstreams"] == {
        "research": {"model_name": "different", "max_tokens": 16},
    }
    options = dict(
        container_image="fixture",
        gateway_binding="primary",
        max_calls=2,
        model_roles=roles,
        external_target=True,
        capabilities=[],
    )
    selected = [(options, None)]
    assert ROLE_UPSTREAM_CAPABILITY in required_capabilities(selected)
    check_external_budgets(broker, selected)
    overrides = {"researcher": dict(roles["researcher"], temperature=0.6)}
    with pytest.raises(ValueError, match="does not admit the requested model role"):
        check_external_budgets(broker, [(dict(options, model_roles=overrides), None)])
    health["capabilities"].remove(ROLE_UPSTREAM_CAPABILITY)
    with pytest.raises(ValueError, match=ROLE_UPSTREAM_CAPABILITY):
        check_external_budgets(SimpleNamespace(health=lambda: health), selected)
    with pytest.raises(ValueError, match="Invalid model sub-role options"):
        role_options({"researcher": {"base_url": "http://untrusted.invalid"}})


def test_old_role_receipt_preserves_aggregate_schema():
    records = [
        dict(
            model_role="writer",
            model="same",
            request_policy={"max_tokens": 16},
            usage=dict(prompt_tokens=4, completion_tokens=2),
        )
    ]
    assert role_usage(records) == {"writer": dict(call_count=1, complete=True, input_tokens=4, output_tokens=2)}


def test_local_roles_from_host_yaml(tmp_path, monkeypatch):
    environment(monkeypatch)
    config = tmp_path / "roles.yaml"
    config.write_text(
        "model_bindings:\n  review:\n    model_name: reviewer-model\n"
        "    base_url: https://review.invalid/v1\n    api_key_env: REVIEW_KEY\n"
    )
    monkeypatch.setenv("CORSI_BROKER_ROLE_UPSTREAMS_FILE", str(config))
    monkeypatch.setenv("CORSI_BROKER_ROLE_UPSTREAMS", "{}")
    monkeypatch.setenv("REVIEW_KEY", "test-review")
    options = dict(backend="liteagent", max_turns=2, model_roles={"reader": {"upstream": "review"}})
    upstream = gateway_policy([(options, None)])["gateways"]["same"]["role_upstreams"]["review"]
    assert (upstream["model_name"], upstream["base_url"], upstream["api_key"]) == (
        "reviewer-model",
        "https://review.invalid/v1",
        "test-review",
    )


def test_artifact_limits_accept_integer_products(monkeypatch):
    from corsi.substrate.sandbox.options import broker_options, deployment_artifact_limit
    from corsi.substrate.yaml_config import load_configuration

    monkeypatch.setenv("CORSI_BROKER_MAX_ARTIFACT_BYTES", "256 * 1024 * 1024")
    assert deployment_artifact_limit() == 256 * 1024**2
    config = load_configuration("execution_artifacts: {}\nmax_artifact_bytes: 128 * 1024 * 1024\n")
    options = broker_options(config)
    assert options["max_artifact_bytes"] == 128 * 1024**2
    with pytest.raises(ValueError):
        broker_options({"execution_artifacts": {}, "max_artifact_bytes": "2 ** 20"})
