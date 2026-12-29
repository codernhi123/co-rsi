# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
import json
from types import SimpleNamespace

import pytest

from corsi.contracts.models import OperatorContext, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.diagnose.structured_rca_diagnoser import StructuredRCADiagnoser
from corsi.substrate.configuration import ConfigurationError
from tests.support.rollout_report import report

pytestmark = pytest.mark.unit


class Model:
    def __init__(self, replies):
        self.replies = iter(replies)
        self.inputs = []

    async def invoke(self, *, messages):
        self.inputs.append(messages)
        return json.dumps(next(self.replies))


def test_disabled_preserves_single_call_without_history():
    model = Model([dict(summary="No changes", findings=[])])
    ctx = OperatorContext(call_id="test", llm=model, record=lambda *args: None)
    result = StructuredRCADiagnoser({"solver": ["main.py"]}).diagnose(
        ScopeView("parent", {"main.py": b"code"}), report(), ctx
    )
    assert result.summary == "No changes"
    assert len(model.inputs) == 1
    assert "history_results" not in json.loads(model.inputs[0][1]["content"])


def test_query_results_reach_model_and_final_output_is_validated():
    model = Model([dict(history_queries=[dict(kind="insights")]), dict(summary="Use prior evidence", findings=[])])
    records = []
    insight = SimpleNamespace(
        kind="failure",
        summary="prior rejected artifact",
        evidence_ids=("ev-1",),
    )
    ctx = OperatorContext(
        call_id="test",
        llm=model,
        record=lambda *args: records.append(args),
        state=SimpleNamespace(insights=lambda limit=12: (insight,)),
    )
    result = StructuredRCADiagnoser({"solver": ["main.py"]}, history_enabled=True).diagnose(
        ScopeView("parent", {"main.py": b"code"}), report(), ctx
    )
    data = json.loads(model.inputs[1][1]["content"])
    assert data["history_results"][0]["response"]["insights"][0]["summary"] == "prior rejected artifact"
    assert data["history_queries_remaining"] == 7
    assert result.parent_snapshot_id == "parent"
    assert any(name == "diagnosis-history-0" for name, _ in records)


def test_exhausted_budget_requires_final_diagnosis():
    model = Model([dict(history_queries=[dict(kind="candidates")])] * 2)
    ctx = OperatorContext(
        call_id="test",
        llm=model,
        record=lambda *args: None,
        state=SimpleNamespace(insights=lambda limit=12: (), records=lambda limit=12: ()),
    )
    with pytest.raises(InvalidOperatorOutput, match="exhausted"):
        StructuredRCADiagnoser({"solver": ["main.py"]}, True, 1).diagnose(
            ScopeView("parent", {"main.py": b"code"}), report(), ctx
        )
    assert len(model.inputs) == 2


@pytest.mark.parametrize(
    "config",
    [
        dict(history_enabled="true"),
        dict(history_max_queries=33),
    ],
)
def test_invalid_limits_rejected(config):
    with pytest.raises(ConfigurationError):
        StructuredRCADiagnoser({"solver": ["main.py"]}, **config)
