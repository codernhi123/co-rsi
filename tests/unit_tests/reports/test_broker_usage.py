# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""C transport extends the Broker; the original ownership checks stay real."""

import json
from copy import deepcopy

import pytest


def test_model_usage_explanation_is_conservative_and_keeps_raw_facts():
    from corsi.report.usage import explain

    grading = dict(
        metering="none",
        context=dict(purpose="grading_usage"),
        usage=dict(complete=False),
        call_count=None,
    )
    facts = [grading, dict(grading, context=dict(purpose="target_usage"))]
    usage = dict(incomplete_usage=2, unknown_call_counts=2, incomplete_cost=2)
    original = deepcopy((usage, facts))
    value = explain(
        usage,
        facts,
        dict(mode="none", no_model=True),
    )
    assert value == dict(
        deterministic_grading_records=1,
        incomplete_usage=1,
        unknown_call_counts=1,
        incomplete_cost=1,
    )
    assert (usage, facts) == original
    assert explain(usage, facts, dict(mode="none", no_model=False))["incomplete_usage"] == 2


@pytest.mark.parametrize("target_complete", [True, False])
def test_swebench_explains_unmetered_grading_without_hiding_missing_model_data(target_complete):
    from corsi.report.usage import explain

    missing = int(not target_complete)
    facts = [
        dict(
            metering="external",
            context=dict(purpose="target_usage"),
            usage=dict(complete=target_complete),
            call_count=24 if target_complete else None,
        ),
        dict(
            metering="none",
            context=dict(purpose="grading_usage"),
            usage=dict(complete=False),
            call_count=None,
        ),
    ]
    ledger = dict(
        known_tokens=1_678_785,
        incomplete_usage=1 + missing,
        unknown_call_counts=1 + missing,
        incomplete_cost=2,
        unmetered=1,
    )
    original = deepcopy((ledger, facts))
    metering = dict(mode="none", no_model=True)

    assert explain(ledger, facts, metering) == dict(
        deterministic_grading_records=1,
        incomplete_usage=missing,
        unknown_call_counts=missing,
        incomplete_cost=1,
    )
    assert (ledger, facts) == original


def test_new_grading_record_cannot_hide_model_usage_missing_in_older_report(tmp_path):
    from types import SimpleNamespace

    from corsi.report.usage import committed_facts, explain

    model = dict(
        metering="external",
        context=dict(purpose="target_usage"),
        usage=dict(complete=False),
        call_count=None,
    )
    grading = dict(
        metering="none",
        context=dict(purpose="grading_usage"),
        usage=dict(complete=False),
        call_count=None,
    )
    rows = []
    for sequence, fact in [(10, model), (11, grading)]:
        path = f"{sequence}.json"
        (tmp_path / path).write_text(json.dumps(fact))
        rows.append(dict(sequence=sequence, event=dict(artifacts=[dict(path=path)])))
    archive = SimpleNamespace(directory=tmp_path, query=lambda **kwargs: rows)
    frozen = committed_facts(archive, 10)
    assert frozen == [model]
    value = explain(
        dict(incomplete_usage=1, unknown_call_counts=1, incomplete_cost=1),
        frozen,
        dict(mode="none", no_model=True),
    )
    assert value["incomplete_usage"] == value["unknown_call_counts"] == 1
    assert value["deterministic_grading_records"] == 0
