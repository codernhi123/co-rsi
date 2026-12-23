# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Behavior evidence for registered Codex resources, subprocess and Responses wire."""

import yaml

from corsi.application.experiment import load_experiment, plan_experiment


def _codex_hello_world(tmp_path):
    path = tmp_path / "codex-hello-world.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "codex-hello-world",
                "target": {"kind": "agent", "backend": "codex", "system_prompt": ""},
                "orchestrator": {"use": "evaluation", "operators": {}},
                "loop": {"max_attempts": 0, "run_seed": 42},
                "evaluation": {"benchmark": {"use": "hello_world", "config": {"seed": 42, "counts": {"test": 1}}}},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return path


def test_composed_entry_and_old_defaults(tmp_path):
    baseline_path = _codex_hello_world(tmp_path)
    for mode, attempts in [("baseline", 0), ("evolution", 1)]:
        path = {
            "baseline": baseline_path,
            "evolution": "tests/fixtures/evolution/codex-searchqa.yaml",
        }[mode]
        config = load_experiment(path)["config"]
        assert config["target"]["backend"] == "codex"
        assert config["target"]["runtime"]["allow_web_search"] is False
        assert config["loop"]["max_attempts"] == attempts
        assert config["target"]["system_prompt"] == ""
        recipe = plan_experiment(path, "/tmp/not-created-codex-test")["recipe"]
        assert (
            recipe["target"]["adapter"]["config"]["container_image"]
            == config["target"]["runtime"]["container_image"]
        )
        if attempts:
            worker = recipe["worker"]["client"]["config"]
            assert worker["backend"] == "codex"
            assert worker["container_image"] == config["target"]["runtime"]["container_image"]
            assert worker["max_calls"] == 8
            assert recipe["worker"]["client"]["name"] == "AgentClient"
        else:
            assert recipe["worker"] is None
    from corsi.harness.registry import harness

    assert harness("liteagent").wire_api == "chat_completions"
    assert harness("jiuwenswarm").wire_api == "chat_completions"
    assert harness("codex").worker == "corsi.adapters.worker.agent:AgentWorker"
    assert harness("codex").capabilities.supports_worker is True
    assert harness("codex").target == "corsi.adapters.target.local:LocalTarget"


def test_retired_python_core_recipe_and_changed_runtime_identity_fail(tmp_path):
    import pytest
    import yaml

    from corsi.application.experiment import ExperimentError

    path = _codex_hello_world(tmp_path)
    config = load_experiment(path)["config"]
    config["target"]["components"] = {"code": ["python_core/loop.py"]}
    legacy = tmp_path / "legacy.yaml"
    legacy.write_text(yaml.safe_dump(config))
    with pytest.raises(ExperimentError, match="Python-core Codex snapshots are retired"):
        plan_experiment(legacy, tmp_path / "run")

    config = load_experiment(path)["config"]
    config["target"]["runtime"]["runtime_identity"]["version"] = "0.147.0"
    legacy.write_text(yaml.safe_dump(config))
    with pytest.raises(ExperimentError, match="Frozen official Codex runtime identity differs"):
        plan_experiment(legacy, tmp_path / "run")
