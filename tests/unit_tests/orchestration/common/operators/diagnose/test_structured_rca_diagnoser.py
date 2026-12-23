# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json

import pytest

from corsi.contracts.models import ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.diagnose.structured_rca_diagnoser import parse_diagnosis
from tests.support.rollout_report import report

pytestmark = pytest.mark.unit


def finding():
    return dict(
        observation="Task failed",
        hypothesis="Implementation may be wrong",
        task_ids=["t0"],
        paths=["main.py"],
        components=["solver"],
        insufficient_evidence="No trace",
    )


def test_structured_diagnosis_separates_evidence_and_hypothesis():
    result = parse_diagnosis(
        json.dumps(dict(summary="Investigate solver", findings=[finding()])),
        ScopeView("parent", {"main.py": b"code"}),
        report(),
        {"solver": ["main.py"]},
    )
    assert result.parent_snapshot_id == "parent"
    assert result.findings[0].task_ids == ("t0",)
    assert result.findings[0].observation != result.findings[0].hypothesis
    assert result.findings[0].insufficient_evidence == "No trace"


@pytest.mark.parametrize(
    "key,value",
    [
        pytest.param("task_ids", ["test"], id="unobserved-task"),
        pytest.param("paths", ["private/answer.json"], id="hidden-path"),
        ("observation", ""),
    ],
)
def test_invalid_model_references_and_schema_fail(key, value):
    item = dict(finding(), **{key: value})
    with pytest.raises(InvalidOperatorOutput):
        parse_diagnosis(
            json.dumps(dict(summary="summary", findings=[item])),
            ScopeView("parent", {"main.py": b"code"}),
            report(),
            {"solver": ["main.py"]},
        )


def test_duplicate_json_keys_fail():
    with pytest.raises(InvalidOperatorOutput):
        parse_diagnosis('{"summary":"a","summary":"b","findings":[]}', ScopeView("parent", {}), report(), {})
