# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""A component algorithm through public YAML, native Worker and Docker tasks."""

import json
import os

import pytest
import yaml

from corsi.application.experiment import load_experiment, prepare_experiment
from corsi.application.experiment_run import execute
from corsi.application.resource_transfer import selected_resources
from corsi.report.reporting import read_report
from tests.support.container_resources import assert_clean
from tests.support.liteagent_http import provider
from tests.system_tests.substrate.sandbox.broker_experiment import (
    experiment_broker_scene as experiment_broker_scene,
)
from tests.unit_tests.run.experiment_configurations import configuration, write_single_config
from tests.unit_tests.run.synthetic_benchmark_plan import install_synthetic_benchmark

pytestmark = pytest.mark.skipif(not os.environ.get("CORSI_TASK_IMAGE"), reason="Requires Docker task image and socket")
pytestmark = [pytestmark, pytest.mark.usefixtures("experiment_broker_scene"), pytest.mark.live_env]


@pytest.mark.usefixtures("local_component_checks")
def test_component_accepts_then_rejects_and_transfers_selected_runtime(tmp_path, monkeypatch):
    install_synthetic_benchmark(monkeypatch)
    counters = dict(diagnose=0, optimize=0)
    requests, workers = [], []
    marker = "COMPONENT_RCA_CODE_LOADED"

    def reply(response):
        request = requests[-1]
        text = str(request["messages"])
        if request["model"] == "worker-test":
            workers.append(request)
            assert all(
                marker not in text for marker in ("VAL_QUESTION", "TEST_QUESTION", "GATE_QUESTION", "SEALED_QUESTION")
            )
            assert not request.get("tools")
            if "Diagnose the visible parent implementation" in text:
                counters["diagnose"] += 1
                index = counters["diagnose"]
                findings = [
                    dict(
                        observation="Train response can improve",
                        hypothesis="Grounded component correction",
                        task_ids=["train-0"],
                        paths=["runtime/agent.py" if index == 1 else "prompts/system.md"],
                        components=["agent_loop" if index == 1 else "instructions"],
                        insufficient_evidence="",
                    )
                ]
                result = dict(summary="Current Train diagnosis", findings=findings)
            else:
                counters["optimize"] += 1
                assert '"history": []' in text
                if counters["optimize"] == 1:
                    result = dict(
                        operations=[
                            dict(
                                op="replace",
                                path="runtime/agent.py",
                                old_text='resources.system_prompt += "\\n\\n" + system_prompt_append',
                                new_text=(f'resources.system_prompt += "\\n\\n{marker}\\n" + system_prompt_append'),
                            )
                        ]
                    )
                else:
                    result = dict(
                        operations=[
                            dict(
                                op="write",
                                path="prompts/system.md",
                                content="A harmless revised instruction",
                            )
                        ]
                    )
            response["choices"][0]["message"]["content"] = json.dumps(result)
        else:
            response["choices"][0]["message"]["content"] = "42" if marker in text else "wrong"

    path = tmp_path / "experiment.yaml"
    path.write_text(
        yaml.safe_dump(
            configuration(
                benchmark="searchqa",
                method="component",
                mode="evolution",
                harness="liteagent",
                dataset="sampled",
                overrides=dict(
                    training=dict(num_epochs=3, batch_size=1),
                    benchmark=dict(config=dict(counts=dict(train=1, val=1, test=1))),
                    agent=dict(
                        target=dict(
                            container_image=os.environ["CORSI_TASK_IMAGE"],
                            max_tokens=256,
                            max_turns=1,
                            max_calls=2,
                            timeout=40,
                        ),
                        worker=dict(execution="process", max_tokens=4096),
                    ),
                ),
            )
        )
    )
    write_single_config(path, yaml.safe_load(path.read_text()))
    root = tmp_path / "experiment"
    with provider(host="0.0.0.0", transform=reply) as (llm, recorded):
        requests = recorded
        # The Broker fixture routes the container Target to this provider separately.
        for key, value in dict(
            OPENAI_API_KEY=llm["api_key"],
            OPENAI_BASE_URL=llm["base_url"],
            MODEL_NAME="target-test",
            WORKER_MODEL_NAME="worker-test",
        ).items():
            monkeypatch.setenv(key, value)
        prepared, code = execute(root, config=path, offline=True, prepare_only=True)
        assert code == 0 and prepared["model_calls"] == 0 and not requests
        result, code = execute(root, resume=True, audit_final=True)
        assert code == 0 and result["final_complete"] and result["metrics"]["correct"] == 1
        report = read_report(root / "run")
        terminals = [attempt["terminal"]["event"] for attempt in report["attempts"]]
        assert [terminal["status"] for terminal in terminals] == [
            "promoted",
            "rejected_gate",
        ]
        assert "quality_ok=True" in terminals[0]["reason"]
        assert "quality_ok=False" in terminals[1]["reason"]
        assert counters == dict(diagnose=2, optimize=2) and len(workers) == 4
        assert len([e for e in report["evaluations"] if e["split"] == "test"]) == 1
        assert (
            next(e for e in report["evaluations"] if e["split"] == "test")["snapshot_id"] == report["selected_version"]
        )
        detail = json.loads((root / "reports/evolution.json").read_bytes())
        assert detail["selected_changes"] == [dict(path="runtime/agent.py", component="code", kind="modified")]
        assert detail["cost_groups"]["worker_diagnose"]["known_calls"] == 2
        assert detail["cost_groups"]["worker_optimize"]["known_calls"] == 2
        assert sum(v["known_calls"] for v in detail["cost_groups"].values()) == len(requests)
        count = len(requests)
        resumed, code = execute(root, resume=True, audit_final=True)
        assert code == 0 and resumed["metrics"] == result["metrics"] and len(requests) == count
        _, files, _ = selected_resources(root / "run", ["code"])
        assert marker.encode() in files["runtime/agent.py"].content
        config = load_experiment(path)["config"]
        config.pop("scope", None)
        config.pop("worker", None)
        config.update(
            transfer={"from": str(root / "run"), "resources": ["code"], "method": config["orchestrator"]["use"]},
            orchestrator=dict(use="evaluation", config={}, operators={}),
        )
        config["loop"]["max_attempts"] = 0
        transfer = tmp_path / "transfer.yaml"
        transfer.write_text(yaml.safe_dump(config))
        recipe = prepare_experiment(transfer, tmp_path / "transferred", offline=True)
        assert (recipe.parent / "source/runtime/agent.py").read_bytes() == files["runtime/agent.py"].content
    assert_clean()
