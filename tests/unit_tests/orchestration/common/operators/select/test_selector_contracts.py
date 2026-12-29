# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated greedy-best and pareto selector contracts."""

import dataclasses
import itertools

import pytest

from corsi.contracts.models import OperatorContext, VersionSummary
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.select.greedy_best import GreedyBest
from corsi.orchestration.operator.select.pareto_selector import ParetoSelector
from tests.support.rollout_report import METRICS

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("direction", ["maximize", "minimize"])
def test_select_is_permutation_stable_and_prefers_latest_tie(direction):
    versions = [VersionSummary("root", 1, 0), VersionSummary("b", 1, 1), VersionSummary("a", 1, 1)]
    ctx = OperatorContext(call_id="a", config=dict(direction=direction))
    for permuted in itertools.permutations(versions):
        assert GreedyBest().select(permuted, (), ctx).parent_id == "a"
    versions.append(VersionSummary("better", 2 if direction == "maximize" else 0, 0))
    assert GreedyBest().select(versions, (), ctx).parent_id == "better"
    with pytest.raises(ValueError):
        GreedyBest().select([], (), ctx)
    with pytest.raises(ValueError):
        GreedyBest().select([VersionSummary("missing")], (), ctx)


def version(name, score, cost):
    return VersionSummary(name, score, 0, dict(target_cost=cost), METRICS, "same")


def test_frontier_excludes_dominated_versions_and_seed_is_repeatable():
    versions = (version("a", 3, 3), version("b", 2, 2), version("dominated", 1, 4))
    operator = ParetoSelector("target_cost")
    choices = set()
    for seed in range(30):
        ctx = OperatorContext(call_id="a", config=dict(direction="maximize", seed=seed))
        selection = operator.select(versions, (), ctx)
        assert selection == operator.select(tuple(reversed(versions)), (), ctx)
        choices.add(selection.parent_id)
    assert choices == {"a", "b"}


def test_minimize_and_invalid_cost_or_conditions():
    ctx = OperatorContext(call_id="a", config=dict(direction="minimize", seed=0))
    operator = ParetoSelector("target_cost")
    assert operator.select((version("a", 3, 3), version("b", 2, 2)), (), ctx).parent_id == "b"


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(dataclasses.replace(version("a", 1, 1), metrics={}), id="empty-metrics"),
        pytest.param(dataclasses.replace(version("a", 1, 1), conditions_id=None), id="missing-conditions"),
        pytest.param(version("a", 1, float("nan")), id="nan-cost"),
        pytest.param(version("a", 1, -1), id="negative-cost"),
    ],
)
def test_pareto_selector_rejects_invalid_cost_or_conditions(bad):
    ctx = OperatorContext(call_id="a", config=dict(direction="minimize", seed=0))
    operator = ParetoSelector("target_cost")
    with pytest.raises(InvalidOperatorOutput):
        operator.select((bad,), (), ctx)
