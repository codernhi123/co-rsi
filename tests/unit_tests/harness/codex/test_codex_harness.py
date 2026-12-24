# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Behavior evidence for registered Codex resources, subprocess and Responses wire."""

import json

import pytest

from corsi.application.experiment import load_experiment, plan_experiment
from corsi.harness.codex import materialize_benchmark, normalize_options
from corsi.substrate.sandbox.gateways.responses import ResponsesGateway, normalized_usage
from tests.support.codex_provider import events, provider


def test_codex_has_no_invented_turn_limit(tmp_path):
    import yaml

    cfg = tmp_path / "codex.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "name": "codex-hello",
                "target": {"kind": "agent", "backend": "codex", "system_prompt": ""},
                "orchestrator": {"use": "evaluation", "operators": {}},
                "loop": {"max_attempts": 0, "run_seed": 42},
                "evaluation": {"benchmark": {"use": "hello_world", "config": {"seed": 42, "counts": {"test": 1}}}},
            }
        ),
        encoding="utf-8",
    )
    options = load_experiment(cfg)["config"]["target"]["runtime"]
    assert "max_turns" not in normalize_options(options)
    with pytest.raises(ValueError, match="native loop"):
        normalize_options(dict(options, max_turns=10))
    with pytest.raises(ValueError, match="allow_web_search must be boolean"):
        normalize_options(dict(options, allow_web_search="false"))


@pytest.mark.parametrize("raw", [b"data: [DONE]\n\n"])
def test_truncated_or_missing_usage_response_is_not_success(tmp_path, raw):
    with provider([raw]) as (url, requests):
        gateway = ResponsesGateway(
            dict(
                llm=dict(model_name="test", api_key="fixture", base_url=url, max_tokens=128),
                max_calls=3,
                timeout=5,
            ),
            tmp_path / "audit",
        )
        status, _ = gateway.invoke(dict(input=[], stream=True))
        assert status == 502
        (record,) = json.loads(gateway.audit_path.read_bytes())["records"]
        assert record["error"] and record["usage"] is None
        assert [path for path, _ in requests] == ["/v1/responses"]

    bad_usage = events().replace(b'"total_tokens": 23', b'"total_tokens": 24')
    with provider([bad_usage]) as (url, requests):
        gateway = ResponsesGateway(
            dict(
                llm=dict(model_name="test", api_key="test", base_url=url, max_tokens=128),
                max_calls=1,
                timeout=3,
            ),
            tmp_path / "audit-usage",
        )
        status, _ = gateway.invoke(dict(input=[], stream=True, model="changed"))
        assert status == 502 and gateway.audit["records"][0]["usage"] is None
        with pytest.raises(ValueError, match="budget"):
            gateway.invoke(dict(input=[], stream=True))
        assert len(requests) == 1
    assert normalized_usage(dict(input_tokens=2, output_tokens=1, total_tokens=4)) is None


def test_pinned_resources_match_inventory():
    from corsi.harness.codex import RESOURCES, release_identity

    assert release_identity()["tag"] == "rust-v" + release_identity()["version"]
    assert len(release_identity()["commit"]) == 40
    assert not (RESOURCES / "python_core").exists()


def test_codex_manifest_inventory_and_worker_roles(tmp_path):
    from corsi.adapters.shared.backends import create_worker
    from corsi.adapters.worker.agent import ACPWorker
    from corsi.harness.components import backend_rules
    from corsi.harness.registry import harness, resolve

    selected = harness("codex")
    assert backend_rules(selected, {"prompt": ["AGENTS.md"]}) == {"prompt": ["AGENTS.md"]}
    with pytest.raises(ValueError, match="outside the registered"):
        backend_rules(selected, {"skill": ["python_core/loop.py"]})
    assert isinstance(create_worker({}, "codex"), ACPWorker)
    source = materialize_benchmark(tmp_path / "source")
    assert set(resolve(selected.resource_inventory)("text")) == {
        p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()
    }
    plan = plan_experiment("tests/fixtures/evolution/codex-searchqa.yaml", tmp_path / "planned")
    assert plan["recipe"]["target"]["adapter"]["name"] == "LocalTarget"
    worker = plan["recipe"]["worker"]["client"]
    assert worker["name"] == "AgentClient"
    assert worker["config"]["backend"] == "codex"
