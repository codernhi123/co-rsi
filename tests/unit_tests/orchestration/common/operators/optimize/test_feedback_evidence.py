# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Diagnose evidence must remain valid after the editor's second budget."""

import json

import pytest

from corsi.orchestration.operator.optimize import llm_patch_mutator

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("limit", [0, 1, 1000, 12000])
def test_editor_second_budget_preserves_nested_json_and_late_task_answers(limit):
    original = [
        dict(task_id=f"task-{i}", answer=f"Wrong {i}", trace=[dict(text='\\"\n中文' * 20000)]) for i in range(2)
    ]
    summary = json.dumps(
        dict(
            analysis="Inspect both failures",
            reflection_evidence=dict(evidence=json.dumps(original, ensure_ascii=False)),
        ),
        ensure_ascii=False,
    )
    feedback, omissions = llm_patch_mutator.feedback_input(summary, limit)
    encoded = feedback["reflection_evidence"]["evidence"]
    evidence = json.loads(encoded)
    assert len(encoded) <= max(1, limit)
    assert feedback["analysis"] == "Inspect both failures"
    assert omissions[0]["path"] == ["reflection_evidence", "evidence"]
    if limit >= 1000:
        assert [i["task_id"] for i in evidence] == ["task-0", "task-1"]
        assert [i["answer"] for i in evidence] == ["Wrong 0", "Wrong 1"]


def test_plain_text_omission_retains_existing_behavior():
    feedback, omissions = llm_patch_mutator.feedback_input("plain diagnostic text", 5)
    assert feedback == "plain\n[inline content omitted; full diagnostic artifact retained]"
    assert omissions == [dict(path=[], omitted_characters=16)]
