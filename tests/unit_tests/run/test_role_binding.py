# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Assemble Target and Worker roles from authored and frozen inputs."""

import yaml

from corsi.adapters.worker.client import AgentClient
from corsi.application.doctor import diagnose
from corsi.application.experiment import load_experiment, plan_experiment
from corsi.kernel.runtime import operator_class


def test_frozen_recipe_uses_same_worker_operation_selection_as_preview(tmp_path):
    from tests.unit_tests.run.experiment_configurations import configuration

    raw = configuration(benchmark="searchqa", method="ahe", harness="jiuwenswarm")
    raw["worker"].update(edit_max_turns=9, edit_timeout=321, max_calls=30, llm_max_retries=1)
    raw["worker"].pop("timeout", None)
    raw["target"]["runtime"].pop("timeout", None)
    authored = tmp_path / "ahe.yaml"
    authored.write_text(yaml.safe_dump(raw))
    resolved = load_experiment(authored)
    assert resolved["roles"]["target"]["backend"] == "jiuwenswarm"
    assert resolved["roles"]["worker"]["operations"]["edit"]["max_turns"] == 9
    assert resolved["roles"]["worker"]["operations"]["edit"]["timeout"] == 321
    assert resolved["roles"]["worker"]["operations"]["ask"]["max_turns"] == 1
    assert resolved["config"]["worker"]["timeout"] == 120
    assert resolved["config"]["target"]["runtime"]["timeout"] == 120
    checks = diagnose(experiment=authored, components=True, run_dir=tmp_path)["checks"]
    assert next(row for row in checks if row["id"] == "config.components")["status"] == "pass"
    authored.unlink()
    plan = plan_experiment(authored, tmp_path / "input", frozen=resolved)
    recipe = plan["recipe"]
    target = recipe["target"]["adapter"]["config"]
    assert target["backend"] == "jiuwenswarm"
    assert target["container_image"] == "corsi-jiuwenswarm:latest"
    assert {"environment", "source_dir", "python_executable"}.isdisjoint(target)
    optimize = recipe["orchestrator"]["operators"]["optimize"]
    assert optimize["name"] == "AHELiteAgentMutator"
    operator_class(optimize).normalize_config(optimize["config"], base_dir=tmp_path)
    worker = recipe["worker"]["client"]
    assert worker["name"] == "AgentClient"
    options = worker["config"]
    assert {"environment", "source_dir", "python_executable"}.isdisjoint(options)
    normalized = AgentClient.normalize_config(options, base_dir=tmp_path)
    assert normalized["max_turns"] == 1 and normalized["max_calls"] == 30
    assert normalized["model_api"] == "chat_completions"
    assert normalized["reasoning_effort"] == "high" and normalized["llm_max_retries"] == 1
    assert normalized["model_env"] == "WORKER_MODEL_NAME" and normalized["upstream_stream"]
    assert options["backend"] == "liteagent"
    assert options["container_image"] == resolved["roles"]["worker"]["image"]
    assert options["edit_max_turns"] == 9 and options["edit_timeout"] == 321
    assert not (tmp_path / "input").exists()
