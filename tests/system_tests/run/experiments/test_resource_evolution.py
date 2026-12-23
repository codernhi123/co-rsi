# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real public YAML/Runner and native HTTP processes; no external model service."""

import json
from dataclasses import replace

import pytest
import yaml

from corsi.adapters.worker.client import AgentClient
from corsi.application import experiment_run, harness
from corsi.application.experiment import load_experiment
from corsi.application.experiment_run import execute
from corsi.application.resource_transfer import selected_resources
from corsi.cli import main
from corsi.harness.registry import HARNESSES
from corsi.report.comparison import check_inputs
from corsi.report.reporting import read_report
from tests.support.liteagent_http import provider
from tests.support.paths import PROJECT
from tests.unit_tests.run.experiment_configurations import write_single_config
from tests.unit_tests.run.synthetic_benchmark_plan import install_synthetic_benchmark

pytestmark = pytest.mark.replay_e2e


@pytest.fixture
def offline_scene(monkeypatch):
    monkeypatch.setitem(
        HARNESSES,
        "liteagent",
        replace(HARNESSES["liteagent"], target="tests.unit_tests.harness.liteagent.local_execution:LocalTarget"),
    )
    install_synthetic_benchmark(monkeypatch)


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.parametrize("kind", ["skill", "joint"])
def test_public_resource_evolution_selected_audit_cost_and_resume(tmp_path, monkeypatch, offline_scene, kind):
    worker_requests, requests = [], []
    marker = "EVOLVED_GENERAL_RULE"
    prompt_marker = "EVOLVED_SYSTEM_RULE"

    def transform(response):
        request = requests[-1]
        text = str(request["messages"])
        if request["model"] == "worker-test":
            worker_requests.append(request)
            assert not request.get("tools")
            assert "GATE_QUESTION" not in text and "TEST_QUESTION" not in text
            assert "TRAIN_QUESTION" in text
            if kind == "skill":
                output = dict(operations=[dict(
                    op="write", path="skills/main/SKILL.md",
                    content="---\nname: main\ndescription: Evidence procedure\n---\n" + marker + "\n")])
            else:
                output = dict(
                    operations=[
                        dict(op="write", path="prompts/system.md", content=prompt_marker),
                        dict(
                            op="write",
                            path="skills/main/SKILL.md",
                            content="---\nname: main\ndescription: Evidence procedure\n---\n" + marker,
                        ),
                    ]
                )
            response["choices"][0]["message"]["content"] = json.dumps(output)
        elif not any(message["role"] == "tool" for message in request["messages"]):
            response["choices"][0].update(
                finish_reason="tool_calls",
                message={
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "read",
                            "type": "function",
                            "function": {"name": "read_skill", "arguments": '{"skill":"main"}'},
                        }
                    ],
                },
            )
        else:
            saw_skill = any(
                marker in message["content"] for message in request["messages"] if message["role"] == "tool"
            )
            saw_prompt = any(
                prompt_marker in message["content"] for message in request["messages"] if message["role"] == "system"
            )
            response["choices"][0]["message"]["content"] = (
                "42" if saw_skill and (kind == "skill" or saw_prompt) else "wrong"
            )

    from corsi.application.experiment import _merge

    config = tmp_path / "experiment.yaml"
    base = load_experiment(PROJECT / f"tests/fixtures/evolution/{kind}.yaml")["config"]
    override = dict(
        evaluation=dict(benchmark=dict(config=dict(counts=dict(train=1, val=1, test=1)))),
        target=dict(runtime=dict(max_turns=2, max_tokens=256)),
        worker=dict(execution="process", container_image=None, max_tokens=512),
    )
    write_single_config(config, _merge(base, override))
    root = tmp_path / "experiment"
    baseline = tmp_path / "initial"
    source = config.read_bytes()
    with provider(transform=transform) as (llm, recorded):
        requests = recorded
        for key, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME="target-test",
        ).items():
            monkeypatch.setenv(key, value)
        monkeypatch.delenv("WORKER_MODEL_NAME", raising=False)

        def unexpected_worker(*args, **kwargs):
            pytest.fail("Initial evaluation tried to assemble or initialize a Worker")

        def interrupt(*args, **kwargs):
            raise InterruptedError("Interrupted before inputs were published")

        if kind == "skill":
            with monkeypatch.context() as scoped:
                scoped.setattr(harness, "worker_configuration", unexpected_worker)
                scoped.setattr(AgentClient, "__init__", unexpected_worker)
                with scoped.context() as interrupted:
                    interrupted.setattr(experiment_run, "prepare_validated_experiment", interrupt)
                    assert main(["evaluate", "--config", str(config), "--output", str(baseline), "--offline"]) == 1
                assert not requests and not (baseline / "input").exists()
                frozen = json.loads((baseline / "reports/experiment.json").read_text())
                assert frozen["operation"] == "evaluate"
                assert frozen["experiment"] == {k: v for k, v in load_experiment(config).items() if k != "warnings"}
                assert config.read_bytes() == source
                moved = config.rename(config.with_suffix(".moved"))
                receipt = baseline / "reports/experiment.json"
                receipt.write_text(json.dumps(dict(frozen, operation="run")))
                assert main(["run", "--resume", "--output", str(baseline), "--offline"]) == 2
                assert not requests and not (baseline / "input").exists()
                receipt.write_text(json.dumps(frozen))
                assert main(["prepare", "--resume", "--output", str(baseline), "--offline"]) == 0
                assert not requests
                assert main(["evaluate", "--resume", "--output", str(baseline), "--offline"]) == 0
                assert main(["run", "--resume", "--output", str(baseline)]) == 0
                moved.rename(config)
            initial = read_report(baseline / "run")
            assert initial["mode"] == "frozen_evaluation"
            assert initial["selected_version"] == initial["root_id"]
            assert [e["split"] for e in initial["evaluations"]] == ["test"]
            assert not initial["attempts"] and len(requests) == 2
            effective = yaml.safe_load((baseline / "input/recipe.yaml").read_text())
            assert effective["worker"] is None and effective["loop"]["max_attempts"] == 0
            assert effective["orchestrator"]["use"] == "evaluation"
            assert "基线（未演进）" in (baseline / "README.md").read_text()

        evolution_request_start = len(requests)
        monkeypatch.setenv("WORKER_MODEL_NAME", "worker-test")
        if kind == "skill":
            prepared, code = execute(root, config=config, offline=True, prepare_only=True)
            assert code == 0 and prepared["model_calls"] == 0 and len(requests) == 2
            assert main(["evaluate", "--resume", "--output", str(root)]) == 2
            result, code = execute(root, resume=True, audit_final=True)
        else:
            result, code = execute(root, config=config, offline=True, audit_final=True)
        assert code == 0 and result["final_complete"] and result["metrics"]["correct"] == 1
        assert len(worker_requests) == 1
        report = read_report(root / "run")
        if kind == "skill":
            assert report["root_id"] == initial["root_id"]
            check_inputs(baseline, root)
        assert config.read_bytes() == source
        assert report["selected_version"] != report["root_id"]
        assert [e["split"] for e in report["evaluations"]] == ["val", "train", "val", "val", "test"]
        detail = json.loads((root / "reports/evolution.json").read_text())
        assert {c["component"] for c in detail["selected_changes"]} == (
            {"skill"} if kind == "skill" else {"skill", "prompt"}
        )
        assert sum(v["known_tokens"] for v in detail["cost_groups"].values()) == result["usage"]["known_tokens"]
        assert detail["cost_groups"]["test"]["known_calls"] == 2
        if kind == "skill":
            count = len(requests)
            resumed, code = execute(root, resume=True, audit_final=True)
            assert code == 0 and resumed["metrics"] == result["metrics"] and len(requests) == count
            # Historical-root evaluation is independent of the resources edited.
            historical = [
                "evaluate",
                "--output",
                str(root),
                "--snapshot",
                report["root_id"],
                "--split",
                "val",
                "--evaluation-id",
                "historical-root-check",
            ]
            assert main(historical) == 0 and len(requests) == count + 2
            assert main(historical) == 0 and len(requests) == count + 2
            updated = read_report(root / "run")
            assert updated["selected_version"] == report["selected_version"]
            assert (
                next(e for e in updated["evaluations"] if e["evaluation_id"] == "historical-root-check")["snapshot_id"]
                == report["root_id"]
            )
        requested = ["skill"] if kind == "skill" else ["prompt", "skill"]
        provenance, files, _ = selected_resources(root / "run", requested)
        assert provenance["selected_version"] == report["selected_version"]
        assert files["skills/main/SKILL.md"].content.endswith(marker.encode() + (b"\n" if kind == "skill" else b""))
        if kind == "joint":
            assert files["prompts/system.md"].content == prompt_marker.encode()
    (graded_test_request,) = [
        request
        for request in requests[evolution_request_start:]
        if request["model"] == "target-test"
        and any("TEST_QUESTION" in message["content"] for message in request["messages"] if message["role"] == "user")
        and any(message["role"] == "tool" for message in request["messages"])
    ]
    assert any(marker in message["content"] for message in graded_test_request["messages"] if message["role"] == "tool")
    if kind == "joint":
        assert any(
            prompt_marker in message["content"]
            for message in graded_test_request["messages"]
            if message["role"] == "system"
        )


@pytest.mark.usefixtures("direct_evaluation")
@pytest.mark.parametrize("fault", ["invalid", "empty", "budget"])
def test_resource_failure_is_visible_and_does_not_promote(tmp_path, monkeypatch, offline_scene, fault):
    requests = []

    def transform(response):
        if requests[-1]["model"] == "worker-test":
            response["choices"][0]["message"]["content"] = "invalid" if fault == "invalid" else '{"operations":[]}'
        else:
            response["choices"][0]["message"]["content"] = "wrong"

    from corsi.application.experiment import _merge

    config = tmp_path / "bad.yaml"
    base = load_experiment(PROJECT / "tests/fixtures/evolution/skill.yaml")["config"]
    override = dict(
        evaluation=dict(benchmark=dict(config=dict(counts=dict(train=1, val=1, test=1)))),
        target=dict(runtime=dict(max_turns=1, max_tokens=256)),
        worker=dict(execution="process"),
        loop=dict(budget=dict(token_limit=1 if fault == "budget" else 500000)),
    )
    write_single_config(config, _merge(base, override))
    with provider(transform=transform) as (llm, recorded):
        requests = recorded
        for key, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME="target-test",
            WORKER_MODEL_NAME="worker-test",
        ).items():
            monkeypatch.setenv(key, value)
        result, code = execute(tmp_path / "run", config=config, offline=True)
    report = read_report(tmp_path / "run/run")
    assert not any(e["split"] == "test" for e in report["evaluations"])
    if fault == "budget":
        assert result["reason"] == "budget_exhausted"
        assert [request["model"] for request in requests] == ["target-test"]
        (baseline,) = report["evaluations"]
        assert baseline["split"] == "val" and not baseline["complete"]
        assert report["selected_version"] is None and not report["attempts"]
    else:
        assert report["selected_version"] == report["root_id"]
        (attempt,) = report["attempts"]
        event = attempt["terminal"]["event"]
        if fault == "empty":
            assert code == 0 and event["status"] == "no_change"
            assert sum(request["model"] == "worker-test" for request in requests) == 1
        else:
            assert event["status"] == "failed" and event["stage"] == "optimize"
            assert "Invalid operations JSON" in event["reason"]
