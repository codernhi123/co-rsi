# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Batch callback contracts and deterministic four-factor ranking behavior."""

import pytest

from corsi.contracts.models import OperatorContext, ParentSelection, VersionSummary
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.select.batch_function import BatchFunctionSelector
from corsi.orchestration.operator.select.quality_exploration import select_parents

REF = dict(module="corsi.orchestration.operator.select.quality_exploration", name="select_parents")


def evolution_tree(nodes=()):
    return {"revision": "r", "primary_metric": "score", "nodes": list(nodes)}


def context(direction="maximize"):
    records = {}
    return OperatorContext(
        call_id="select",
        config=dict(direction=direction, primary_metric="score"),
        record=records.__setitem__,
    ), records


def child(parent, score=None, status="retained", complete=True):
    return dict(
        parent_snapshot_id=parent,
        snapshot_id="child",
        status=status,
        evaluations=[]
        if score is None
        else [dict(snapshot_id="child", purpose="val", complete=complete, metrics={"score": score})],
    )


def test_quality_top_four_are_stable_for_reordered_inputs_and_metric_direction():
    versions = tuple(VersionSummary(p, i + 1) for i, p in enumerate("abcdef"))
    ctx, records = context()
    tree = evolution_tree()
    selector = BatchFunctionSelector(
        REF, parameters=dict(quality_weight=1, gain_weight=0, exploration_weight=0, stagnation_weight=0)
    )
    assert selector.select(versions, (), ctx, evolution_tree=tree).parent_ids == tuple("fedc")
    assert selector.select(tuple(reversed(versions)), (), ctx, evolution_tree=tree).parent_ids == tuple("fedc")
    ctx, _ = context(direction="minimize")
    assert selector.select(versions, (), ctx, evolution_tree=tree).parent_ids == tuple("abcd")
    assert records["parent-priorities"]["tree_revision"] == "r"


def test_equal_scores_and_bootstrap_cover_pool_then_recompute_virtual_visits():
    versions = (VersionSummary("a", 1), VersionSummary("b", 1))
    ctx, records = context()
    tree = evolution_tree()
    result = BatchFunctionSelector(REF, count=5).select(versions, (), ctx, evolution_tree=tree)
    assert result.parent_ids == ("a", "b", "a", "b", "a")
    allocations = records["parent-priorities"]["allocations"]
    assert allocations[2]["exploration"] < allocations[0]["exploration"]
    assert BatchFunctionSelector(REF).select(versions[:1], (), ctx, evolution_tree=tree).parent_ids == ("a",) * 4


def test_exploration_does_not_count_pending_or_infrastructure_failure():
    ctx, records = context()
    tree = evolution_tree([child("a", 1), child("b", status="failed"), child("b", 2, complete=False)])
    params = dict(quality_weight=0, gain_weight=0, exploration_weight=1, stagnation_weight=0)
    result = BatchFunctionSelector(REF, count=1, parameters=params).select(
        (VersionSummary("a", 1), VersionSummary("b", 1)), (), ctx, evolution_tree=tree
    )
    assert result.parent_ids == ("b",)
    ranking = {r["snapshot_id"]: r for r in records["parent-priorities"]["ranking"]}
    assert ranking["a"]["visits"] == 1 and ranking["b"]["visits"] == 0
    assert ranking["b"]["stagnation"] == 0


def test_gain_and_stagnation_distinguish_progress_from_repeated_exploration():
    nodes = [child("a", 110), child("a", 100), child("a", 100), child("b", 100), child("b", 120), child("b", 130)]
    ctx, records = context()
    tree = evolution_tree(nodes)
    versions = (VersionSummary("a", 100), VersionSummary("b", 100))
    result = BatchFunctionSelector(REF, count=1).select(versions, (), ctx, evolution_tree=tree)
    assert result.parent_ids == ("b",)
    rows = {r["snapshot_id"]: r for r in records["parent-priorities"]["ranking"]}
    assert rows["a"]["visits"] == rows["b"]["visits"] == 3
    assert rows["a"]["stagnant_attempts"] == 2 and rows["b"]["stagnant_attempts"] == 0
    assert rows["b"]["gain"] > rows["a"]["gain"]
    assert set(records["parent-priorities"]["weights"]) == {"quality", "gain", "exploration", "stagnation"}


def test_minimize_gain_window_and_noise_margin():
    ctx, records = context(direction="minimize")
    tree = evolution_tree([child("a", 90), child("a", 99.5), child("b", 95)])
    select_parents(
        (VersionSummary("a", 100), VersionSummary("b", 100)),
        (),
        count=1,
        ctx=ctx,
        recent_window=1,
        min_relative_gain=0.01,
        evolution_tree=tree,
    )
    rows = {r["snapshot_id"]: r for r in records["parent-priorities"]["ranking"]}
    assert rows["a"]["gain"] == 0 and rows["a"]["stagnant_attempts"] == 1
    assert rows["b"]["gain"] == 1 and rows["b"]["stagnant_attempts"] == 0


@pytest.mark.parametrize(
    "parameters",
    [
        dict(quality_weight=-1),
        dict(quality_weight=0, gain_weight=0, exploration_weight=0, stagnation_weight=0),
    ],
)
def test_invalid_weights_fail_closed(parameters):
    ctx, _ = context()
    with pytest.raises(ValueError):
        BatchFunctionSelector(REF, parameters=parameters).select(
            (VersionSummary("a", 1),), (), ctx, evolution_tree=evolution_tree()
        )


def test_custom_callback_result_is_validated_and_exceptions_propagate():
    ctx, _ = context()
    tree = evolution_tree()
    selector = BatchFunctionSelector(REF)

    def select_outside(*a, **kw):
        return ParentSelection(("outside",) * 4, ("reason",) * 4)

    selector.function = select_outside
    with pytest.raises(InvalidOperatorOutput):
        selector.select((VersionSummary("a", 1),), (), ctx, evolution_tree=tree)

    def select_none(*a, **kw):
        return None

    selector.function = select_none
    with pytest.raises(InvalidOperatorOutput):
        selector.select((VersionSummary("a", 1),), (), ctx, evolution_tree=tree)

    def fail(*a, **kw):
        raise RuntimeError("policy failed")

    selector.function = fail
    with pytest.raises(RuntimeError, match="policy failed"):
        selector.select((VersionSummary("a", 1),), (), ctx, evolution_tree=tree)


def test_unknown_callback_parameters_rejected_and_missing_scores_not_fabricated():
    with pytest.raises(TypeError):
        BatchFunctionSelector.normalize_config(dict(function=REF, parameters={"typo": 1}), base_dir=None)
    ctx, _ = context()
    with pytest.raises(ValueError, match="finite formal"):
        BatchFunctionSelector(REF).select((VersionSummary("a"),), (), ctx, evolution_tree=evolution_tree())
