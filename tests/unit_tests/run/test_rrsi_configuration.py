# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RRSI example settings and the Recipe's single-controller contract."""

import pytest

from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import RecipeError, normalize_recipe
from tests.unit_tests.algorithm.rrsi.rrsi_recipe import recipe


def test_rrsi_example_resolves_current_base_without_data_or_model_calls(tmp_path):
    import yaml

    from corsi.application.experiment import load_experiment

    cfg = tmp_path / "rrsi.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "name": "liteagent-rrsi",
                "target": {"kind": "agent", "backend": "liteagent"},
                "orchestrator": {"preset": "rrsi", "config": {"candidates_per_round": 2}},
                "loop": {"max_attempts": 4},
                "evaluation": {
                    "benchmark": {
                        "use": "searchqa",
                        "variant": "skillopt-hard-f1",
                        "config": {"source": "skillopt2000", "seed": 42, "counts": {"train": 40, "val": 40, "test": 100}},
                    }
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    value = load_experiment(cfg)["config"]
    assert value["loop"]["max_attempts"] == 4
    assert value["orchestrator"]["use"] == "rrsi"
    assert value["orchestrator"]["config"]["candidates_per_round"] == 2
    assert value["orchestrator"]["operators"]["optimize"]["use"] == "rrsi_patch"
    assert value["orchestrator"]["operators"]["filter"]["use"] == "rrsi_critic"
    assert value["evaluation"]["benchmark"]["config"]["counts"] == dict(train=40, val=40, test=100)


def test_rrsi_rejects_a_legacy_second_controller_before_component_dispatch(tmp_path):
    value = recipe(tmp_path)
    value["ace"] = {}
    with pytest.raises(RecipeError):
        normalize_recipe(value, base_dir=tmp_path)
    assert not (tmp_path / "worker.jsonl").exists()


@pytest.mark.usefixtures("local_component_checks")
def test_rrsi_rejects_continuous_mutator_without_proposal_evidence_before_dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv("CORSI_MODEL_API_KEY", "offline-test-placeholder")
    monkeypatch.setenv("CORSI_MODEL_BASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("MODEL_NAME", "offline-model")
    value = recipe(tmp_path)
    from tests.unit_tests.adapters.worker.continuous_session.session_inputs import (
        recipe_with_continuous_session,
    )

    worker = value["worker"]
    recipe_with_continuous_session(value, tmp_path)
    value["worker"] = worker
    with pytest.raises(ValueError, match="declaring corsi.rrsi.proposal.v1"):
        with create_run(normalize_recipe(value, base_dir=tmp_path), run_dir=tmp_path / "run"):
            pytest.fail("Continuous delivery bypassed RRSI proposal evidence")
    assert not (tmp_path / "worker.jsonl").exists()
    assert not (tmp_path / "conversation").exists()
