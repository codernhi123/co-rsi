# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Public baseline and evaluation-only runs use migrated experiment inputs."""

import json
from dataclasses import replace

import pytest
import yaml

from corsi.application.experiment_run import execute
from corsi.harness.registry import HARNESSES
from tests.support.liteagent_http import provider
from tests.support.liteagent_search import offline_scene as offline_scene
from tests.support.synthetic_dataset import install_synthetic_dataset, set_offline_models
from tests.unit_tests.run.experiment_configurations import configuration, entry, write_single_config
from tests.unit_tests.run.experiment_fixture_materialization import write_fixture

pytestmark = [pytest.mark.usefixtures("local_component_checks"), pytest.mark.replay_e2e]


def test_workspace_baseline_completes_and_resumes_without_replaying_test(tmp_path, monkeypatch):
    monkeypatch.setitem(
        HARNESSES,
        "liteagent",
        replace(
            HARNESSES["liteagent"],
            target="tests.unit_tests.harness.liteagent.local_execution:LocalMethodTarget",
        ),
    )
    install_synthetic_dataset(monkeypatch, "searchqa")
    set_offline_models(monkeypatch)
    selected = tmp_path / "local_runs/.rsi_lab/configs/generated/baseline.yaml"
    selected.parent.mkdir(parents=True)
    config = entry(mode="baseline", dataset="sampled")
    config["overrides"] = {"benchmark": {"config": {"counts": {"train": 2, "val": 1, "test": 1}}}}
    selected.write_text(yaml.safe_dump(config), encoding="utf-8")
    migrated = selected.with_name("single.yaml")
    write_fixture(selected, migrated)
    output = tmp_path / "old-result"

    def answer(response):
        response["choices"][0]["message"]["content"] = "42"
        return response

    with provider(transform=answer) as (model, requests):
        monkeypatch.setenv("OPENAI_API_KEY", model["api_key"])
        monkeypatch.setenv("OPENAI_BASE_URL", model["base_url"])
        monkeypatch.setenv("MODEL_NAME", model["model_name"])
        result, code = execute(output, config=migrated, evaluate_only=True, offline=True)
        assert code == 0 and result["final_complete"]
        assert result["metrics"]["correct"] == 1 and len(requests) == 1

        report = output / "reports/report.json"
        selected_version = json.loads(report.read_text())["selected_version"]
        run = output / "run"
        usage = {path.name: path.read_bytes() for path in (run / "usage").glob("*.json")}
        assert usage
        assert not list(run.rglob("artifacts/resource-call-*.json"))
        migrated.unlink()
        resumed, code = execute(output, resume=True, evaluate_only=None, offline=True)
        assert code == 0 and resumed["final_complete"]
        assert resumed["metrics"] == result["metrics"] and len(requests) == 1
        assert json.loads(report.read_text())["selected_version"] == selected_version
        assert resumed["usage"] == result["usage"]
        assert {path.name: path.read_bytes() for path in (run / "usage").glob("*.json")} == usage
        assert not list(run.rglob("artifacts/resource-call-*.json"))
        assert (output / "README.md").is_file()


@pytest.mark.usefixtures("offline_scene")
def test_zero_attempt_ahe_runs_only_frozen_test(tmp_path, monkeypatch):
    document = configuration(
        method="ahe",
        mode="baseline",
        dataset="sampled",
        overrides={
            "evaluation": {"benchmark": {"config": {"counts": {"train": 1, "val": 1, "test": 1}}}},
        },
    )
    # The selected evaluation mode never loads an unused Worker.
    document["worker"] = {"backend": "absent-worker"}
    path = tmp_path / "evaluation.yaml"
    write_single_config(path, document)
    root = tmp_path / "evaluation"
    with provider() as (llm, calls):
        for key, value in {
            "OPENAI_API_KEY": llm["api_key"],
            "OPENAI_BASE_URL": llm["base_url"],
            "MODEL_NAME": "target-test",
            "WORKER_MODEL_NAME": "worker-test",
        }.items():
            monkeypatch.setenv(key, value)
        result, code = execute(root, config=path, offline=True, evaluate_only=True)
        assert code == 0 and result["final_complete"]
    report = json.loads((root / "reports/report.json").read_bytes())
    frozen = yaml.safe_load((root / "input/recipe.yaml").read_text())
    assert report["reason"] == "evaluation_only"
    assert report["attempts"] == [] and report["operators"] == {}
    assert [row["split"] for row in report["evaluations"]] == ["test"]
    assert frozen["worker"] is None and frozen["orchestrator"]["operators"] == {}
    assert [call["model"] for call in calls] == ["target-test"]
