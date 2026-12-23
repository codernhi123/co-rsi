# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Behavior evidence for registered Codex resources, subprocess and Responses wire."""

import json

import pytest

from corsi.application.experiment import load_experiment, plan_experiment
from corsi.harness.codex import materialize_benchmark, normalize_options
from corsi.harness.codex.runner import CodexAdapter
from corsi.substrate.sandbox.gateways.chat import handler
from corsi.substrate.sandbox.gateways.responses import ResponsesGateway, normalized_usage
from tests.support.codex_provider import events, provider, serve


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
    with pytest.raises(ValueError, match="allow_web_search must be boolean"):
        CodexAdapter({}, allow_web_search="false")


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
    from corsi.harness.components import backend_rules
    from corsi.harness.registry import harness, resolve

    selected = harness("codex")
    assert backend_rules(selected, {"prompt": ["AGENTS.md"]}) == {"prompt": ["AGENTS.md"]}
    with pytest.raises(ValueError, match="outside the registered"):
        backend_rules(selected, {"skill": ["python_core/loop.py"]})
    with pytest.raises(ValueError, match="requires a Broker image"):
        create_worker({}, "codex")
    source = materialize_benchmark(tmp_path / "source")
    assert set(resolve(selected.resource_inventory)("text")) == {
        p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()
    }
    plan = plan_experiment("tests/fixtures/evolution/codex-searchqa.yaml", tmp_path / "planned")
    assert plan["recipe"]["target"]["adapter"]["name"] == "LocalTarget"
    worker = plan["recipe"]["worker"]["client"]
    assert worker["name"] == "AgentClient"
    assert worker["config"]["backend"] == "codex"


@pytest.mark.parametrize("code", ["insufficient_quota"])
def test_native_client_does_not_retry_failed_terminal(tmp_path, code):
    pytest.importorskip("openai_codex")
    source = materialize_benchmark(tmp_path / "source")
    working = tmp_path / "task"
    working.mkdir()
    terminal = dict(
        type="response.failed",
        response=dict(
            id="resp_failure",
            status="failed",
            error=dict(code=code, message="fixture non-retryable " + code),
        ),
    )
    raw = b"data: " + json.dumps(terminal).encode() + b"\n\n"
    # A second response would succeed, exposing an incorrect native retry.
    with provider([raw, events("unexpected retry")]) as (url, requests):
        gateway = ResponsesGateway(
            dict(
                llm=dict(model_name="test", api_key="fixture", base_url=url, max_tokens=128),
                max_calls=3,
                timeout=5,
                downstream_sse=True,
            ),
            tmp_path / "audit",
        )
        with serve(handler(gateway)) as routed:
            answer, steps, _, error = CodexAdapter(
                dict(model_name="test", api_key="placeholder", base_url=routed),
                timeout=15,
                _isolated_task=True,
            ).run_task(source, "Answer the question.", working)
        assert len(requests) == 1
        assert error and not answer
        assert ("usageLimitExceeded" if code == "insufficient_quota" else code) in error
        assert any(s["record"]["type"] == "turn/completed" for s in steps)
        record = gateway.audit["records"][0]
        assert record["error"] and record["response_error"] == terminal["response"]["error"]
        assert record["usage"] is None and record["terminal_usage"] is False


def test_native_search_can_be_explicitly_enabled(tmp_path):
    pytest.importorskip("openai_codex")
    source = materialize_benchmark(tmp_path / "source")
    working = tmp_path / "task"
    working.mkdir()
    with provider([events()]) as (url, requests):
        gateway = ResponsesGateway(
            dict(
                llm=dict(model_name="test", api_key="fixture", base_url=url, max_tokens=128),
                max_calls=3,
                timeout=5,
                downstream_sse=True,
                allow_web_search=True,
            ),
            tmp_path / "audit",
        )
        with serve(handler(gateway)) as routed:
            _, _, _, error = CodexAdapter(
                dict(model_name="test", api_key="placeholder", base_url=routed),
                timeout=15,
                allow_web_search=True,
                _isolated_task=True,
            ).run_task(source, "Answer the question.", working)
        assert error is None
        assert len(requests) == 1
        assert any(t["type"] == "web_search" for t in requests[0][1]["tools"])


@pytest.mark.parametrize("response_status", ["incomplete"])
def test_contradictory_completion_stops_provider_retries(tmp_path, response_status):
    pytest.importorskip("openai_codex")
    source = materialize_benchmark(tmp_path / "source")
    working = tmp_path / "task"
    working.mkdir()
    terminal = dict(
        type="response.completed",
        response=dict(
            id="resp_conflict",
            status=response_status,
            usage=dict(input_tokens=20, output_tokens=3, total_tokens=23),
        ),
    )
    if response_status is None:
        terminal["response"].pop("status")
    raw = b"data: " + json.dumps(terminal).encode() + b"\n\n"
    with provider([raw, events("must not accept retry")]) as (url, requests):
        gateway = ResponsesGateway(
            dict(
                llm=dict(model_name="test", api_key="fixture", base_url=url, max_tokens=128),
                max_calls=8,
                timeout=5,
                downstream_sse=True,
            ),
            tmp_path / "audit",
        )
        with serve(handler(gateway)) as routed:
            answer, steps, _, error = CodexAdapter(
                dict(model_name="test", api_key="placeholder", base_url=routed),
                timeout=20,
                _isolated_task=True,
            ).run_task(source, "answer the question", working)
        assert not answer and error and "Upstream Responses protocol error" in error
        assert "stream closed before" not in error
        assert len(requests) == 1
        record = gateway.audit["records"][0]
        assert record["terminal_type"] == "response.completed"
        assert record["response_status"] == response_status
        assert record["terminal_usage"] and record["usage"]["total_tokens"] == 23
        assert record["error"] and gateway.audit["stopped"]
        assert any(s["record"]["type"] == "turn/completed" for s in steps)
