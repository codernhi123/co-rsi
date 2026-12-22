# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify offline retrieval and tournament objectives."""

import pytest

from corsi.substrate.configuration import ConfigurationError
from library.algorithms.memevolve.config import normalize_config
from library.algorithms.memevolve.policy import objective, rank, retrieve, valid_memory


def test_retrieval_policy_changes_order():
    entries = ["bridge old town", "bridge town: check both passages"]
    assert retrieve("bridge town", entries, dict(ranking="overlap", limit=1)) == entries[:1]
    assert retrieve("bridge town", entries, dict(ranking="phrase", limit=1)) == entries[1:]


def test_memory_limit_applies_to_stored_text():
    assert valid_memory(["X" + " " * 511])
    assert not valid_memory(["X" + " " * 512])
    assert not valid_memory([" " * 10])


def test_tournament_pareto_fronts_and_ties():
    assert rank(dict(parent=(0.8, 10, 1), better=(1, 10, 1), cheap=(0.5, 5, 1), tied=(1, 10, 1))) == [
        "better", "tied", "cheap", "parent",
    ]


@pytest.mark.parametrize("usage", [dict(input_tokens=20, output_tokens=2), dict(output_tokens=2)])
def test_objective_requires_complete_target_counts(usage):
    result = dict(elapsed=0.01, token_usage=dict(complete=True, usage=usage))
    item = dict(status="graded", calls=[dict(stage="execute", result=result)])
    report = dict(complete=True, metrics=dict(correct=1), items=[item])
    expected = (1, 22, 0.01) if "input_tokens" in usage else None
    assert objective(report, "correct") == expected
    item["calls"] *= 2
    assert objective(report, "correct") is None


def test_tournament_config_requires_valid_batch_sizes():
    assert normalize_config({})["rounds"] == 1
    with pytest.raises(ConfigurationError):
        normalize_config(dict(batch_size=1, resample=2))
