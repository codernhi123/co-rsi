# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reuse A's component operators through native protocol and resource scopes."""

import json

import pytest

from corsi.algorithm.ahe.swebench.operators.diagnose.paired_component_rca import PairedComponentDiagnose
from corsi.orchestration.operator.diagnose.component_rca import ComponentDiagnose
from tests.unit_tests.orchestration.common.operators.component_workspace import config, workspace
from tests.unit_tests.orchestration.common.operators.resource_responses import Model, context


def test_a_diagnosis_projects_train_and_expands_component_globs(tmp_path):
    store, root, scope = workspace(tmp_path)
    reply = json.dumps(
        dict(
            summary="Use Train observations",
            findings=[
                dict(
                    observation="Measured failure",
                    hypothesis="Implementation issue",
                    task_ids=["train-1"],
                    paths=["runtime/agent.py"],
                    components=["code"],
                    insufficient_evidence="",
                )
            ],
        )
    )
    model, recorded = Model([reply]), {}
    report = dict(
        split="train",
        snapshot_id=root.snapshot_id,
        private="TEST_SECRET",
        items=[
            dict(
                task_id="train-1",
                status="graded",
                scores=dict(correct=0),
                private="GATE_SECRET",
                calls=[
                    dict(
                        stage="execute",
                        result=dict(
                            output=dict(
                                task_prompt="TRAIN_QUESTION",
                                answer="wrong",
                                error=None,
                                private="PRIVATE_GOLD",
                            )
                        ),
                    )
                ],
            )
        ],
    )
    diagnosis = ComponentDiagnose(**config()).diagnose(store.view(root, scope), report, context(model, recorded))
    assert diagnosis.findings[0].components == ("code",)
    assert recorded["component-map"]["components"]["code"] == ["runtime/agent.py"]
    sent = json.dumps(model.requests)
    assert "TRAIN_QUESTION" in sent and all(
        secret not in sent for secret in ("GATE_SECRET", "TEST_SECRET", "PRIVATE_GOLD")
    )
    assert "diagnosis-input" in recorded and "diagnosis-response" in recorded  # A's real artifacts.


@pytest.mark.parametrize("fault", ["usage", "filtered"])
def test_native_errors_are_rejected_before_a_parses_text(tmp_path, fault):
    store, root, scope = workspace(tmp_path)

    class BadModel:
        async def invoke(self, **kwargs):
            return dict(
                output='{"summary":"valid-looking","findings":[]}',
                error=None if fault == "usage" else "filtered",
                records=[],
                agent_usage=dict(complete=fault != "usage"),
            )

    with pytest.raises(ValueError, match="usage incomplete|Worker failed"):
        ComponentDiagnose(**config()).diagnose(
            store.view(root, scope),
            dict(split="train", snapshot_id=root.snapshot_id, items=[]),
            context(BadModel(), {}),
        )


def test_paired_diagnosis_binds_reference_to_train_identity(tmp_path):
    store, root, scope = workspace(tmp_path)
    settings = config()
    reference = dict(
        task_id="train-1",
        content_id="train-content",
        repetition=0,
        resolved=1,
        events=[dict(event="tool_result", tool="REFERENCE_TOOL")],
    )
    settings["reference"] = dict(
        run_id="dsh-run",
        snapshot_id="dsh-snapshot",
        evaluation_id="scored",
        items=[
            reference,
            dict(reference, task_id="held-out", content_id="held-out", events=[dict(tool="HELD_OUT_TOOL")]),
        ],
    )
    report = dict(
        split="train",
        snapshot_id=root.snapshot_id,
        conditions=dict(tasks=[["train-1", "train-content"]]),
        items=[dict(task_id="train-1", repetition=0, status="graded", scores={"resolved": 0}, calls=[])],
    )
    model, recorded = Model(['{"summary":"Compared Train observations","findings":[]}']), {}
    diagnose = PairedComponentDiagnose(**settings)
    diagnose.diagnose(store.view(root, scope), report, context(model, recorded))
    sent = json.dumps(model.requests)
    assert "REFERENCE_TOOL" in sent and "HELD_OUT_TOOL" not in sent
    assert recorded["paired-reference"]["items"] == [
        dict(task_id="train-1", repetition=0, content_id="train-content", resolved=1),
    ]
    report["conditions"]["tasks"] = [["train-1", "different-content"]]
    with pytest.raises(ValueError, match="mismatched reference"):
        diagnose.diagnose(store.view(root, scope), report, context(model, recorded))
