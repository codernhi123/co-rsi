# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The CANN product exposes pipeline without changing the serial stage policy."""

import os

import pytest

from examples.cannbench.src.optimize_operator import build_recipe, prepare_seed
from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs
from tests.unit_tests.examples.cannbench.knowledge_files import resources


def test_delivery_target_cannot_be_silently_ignored_by_specialized_recipe(tmp_path):
    common = dict(operator="level1/exp", evaluation=dict(command="unused", timeout=10))
    with pytest.raises(ValueError, match="requires the default"):
        build_recipe(
            tmp_path, tmp_path, **common, optimization_flow="tree_exploration", max_deliveries=100, max_attempts=1000
        )
    with pytest.raises(ValueError, match="at least max_deliveries"):
        build_recipe(tmp_path, tmp_path, **common, optimization_flow="pipeline", max_deliveries=100, max_attempts=5)


@pytest.mark.skipif(os.name != "posix", reason="Component validation requires POSIX")
@pytest.mark.usefixtures("local_component_checks")
def test_pipeline_preserves_stage_policy_and_sets_evaluation_capacity(tmp_path):
    dataset, source, _ = inputs(tmp_path)
    seed = prepare_seed(
        source,
        tmp_path / "seed",
        dataset_root=dataset,
        operator="level1/exp",
        knowledge_dir=resources(tmp_path / "resources"),
        optimization_flow="pipeline",
    )
    common = dict(operator="level1/exp", agent_uid=10001, evaluation=dict(command="unused", timeout=10))
    serial = build_recipe(dataset, seed, **common).config
    pipeline = build_recipe(
        dataset,
        seed,
        **common,
        optimization_flow="pipeline",
        max_attempts=5,
        evaluation_workers=1,
        max_pending_candidates=2,
    ).config
    assert pipeline["orchestrator"]["operators"] == serial["orchestrator"]["operators"]
    assert pipeline["orchestrator"]["use"] == "default"
    assert pipeline["execution"]["limits"]["evaluation_workers"] == 1
    assert pipeline["execution"]["limits"]["pending_candidates"] == 2
    assert pipeline["loop"]["max_attempts"] == 5
    assert pipeline["loop"]["scheduling"]["quotas"]["search"]["frontier"] == 2
    assert serial["orchestrator"]["use"] == "default"
    continuous = build_recipe(
        dataset,
        seed,
        **common,
        max_attempts=1000,
        generation_workers=4,
        max_pending_candidates=None,
        evaluation_workers=1,
        max_deliveries=100,
    ).config
    settings = continuous["execution"]
    assert settings["parallelism"] == 4
    assert settings["limits"]["pending_candidates"] is None
    assert settings["max_deliveries"] == 100
    assert continuous["loop"]["scheduling"]["quotas"]["search"]["frontier"] == 6
    assert continuous["orchestrator"]["operators"] == serial["orchestrator"]["operators"]
    explicit = build_recipe(
        dataset,
        seed,
        **common,
        max_attempts=8,
        execution=dict(
            parallelism=4,
            advancement="independent",
            replenish_after="terminal",
            max_deliveries=8,
            limits=dict(evaluation_workers=1),
            workspace=dict(contributions=True),
        ),
    ).config
    assert explicit["orchestrator"] == serial["orchestrator"]
    assert explicit["execution"]["workspace"]["contributions"] is True
    assert explicit["execution"]["replenish_after"] == "terminal"
