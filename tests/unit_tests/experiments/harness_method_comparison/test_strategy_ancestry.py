# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline pair audit through prepared public experiment directories."""

import pytest

pytestmark = pytest.mark.unit


def test_a_configuration_has_no_legacy_strategy_ancestors(tmp_path):
    import yaml

    from corsi.application.experiment import load_experiment
    from tests.unit_tests.run.experiment_configurations import configuration

    path = tmp_path / "jiuwenswarm-component.yaml"
    path.write_text(
        yaml.safe_dump(
            configuration(
                benchmark="searchqa",
                method="component",
                harness="jiuwenswarm",
                overrides={"orchestrator": {"operators": {"rollout": {"config": {"batch_size": 8}}}}},
            )
        ),
        encoding="utf-8",
    )
    result = load_experiment(path)
    assert all("/tests/" not in s["path"].replace("\\", "/") for s in result["sources"])
    rollout = result["config"]["orchestrator"]["operators"]["rollout"]
    assert rollout["use"] == "full_or_random_sampler"
    assert rollout["config"]["batch_size"] == 8
