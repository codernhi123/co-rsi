# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated diagnose passthrough truncation and worker train-projection contracts."""

import json
import unittest
from types import SimpleNamespace

import pytest

from corsi.contracts.interfaces import DiagnoseContext, OptimizeContext
from corsi.contracts.models import ScopeView
from corsi.orchestration.operator.diagnose.native_agent import NativeDiagnose
from corsi.orchestration.operator.diagnose.raw_passthrough import RawPassthrough
from corsi.orchestration.operator.optimize.direct_llm_patch import DirectLLMPatch


@pytest.mark.unit
def test_diagnosis_keeps_complete_public_feedback_and_truncation_is_only_in_prompt(solver_workspace):
    store, root, scope = solver_workspace
    view = store.view(root, scope)
    feedback = dict(
        snapshot_id=root.snapshot_id,
        split="train",
        items=[
            dict(task_id="ok", output="x" * 200),
            dict(task_id="bad", status="error", reason="failure"),
        ],
    )
    diagnosis = RawPassthrough().diagnose(view, feedback, DiagnoseContext(call_id="a"))
    assert json.loads(diagnosis.summary) == feedback
    records = {}

    class Model:
        async def invoke(self, **kwargs):
            return '{"operations": []}'

    with store.edit(root, scope) as candidate:
        DirectLLMPatch("Improve", evidence_chars=10).optimize(
            candidate,
            diagnosis,
            OptimizeContext(call_id="a", model=Model(), record=records.__setitem__),
        )
    data = json.loads(records["mutation-input"]["messages"][1]["content"])
    assert data["omissions"] and data["feedback"]["items"][0]["task_id"] == "ok"
    assert "secret.txt" not in str(data)
    assert {f["path"]: f["access"] for f in data["files"]} == {
        "main.py": "editable",
        "reference.txt": "readonly",
    }
    assert json.loads(diagnosis.summary) == feedback


class WorkerTrainProjectionTests(unittest.TestCase):
    def model(self, complete=True):
        calls = []

        async def invoke(**kwargs):
            calls.append(kwargs)
            files = dict(kwargs.get("files", {}))
            if files:
                files["prompts/system.md"] = b"updated"
            return dict(
                output="diagnosis",
                files=files,
                error=None,
                records=[],
                agent_usage=dict(complete=complete, usage=dict(input_tokens=4, output_tokens=2), call_count=1),
            )

        return SimpleNamespace(invoke=invoke), calls

    def test_diagnose_only_projects_train_execution_facts(self):
        model, calls = self.model()
        artifacts = []
        ctx = DiagnoseContext(
            call_id="one",
            config={},
            model=model,
            record=lambda name, value: artifacts.append(value),
        )
        report = dict(
            split="train",
            snapshot_id="parent",
            metrics=dict(correct=0),
            conditions=dict(private="DO_NOT_INCLUDE"),
            items=[
                dict(
                    task_id="train",
                    status="graded",
                    scores=dict(correct=0),
                    calls=[
                        dict(stage="execute", result=dict(output=dict(answer="train answer"))),
                        dict(stage="grade", result=dict(private="DO_NOT_INCLUDE")),
                    ],
                )
            ],
        )
        diagnosis = NativeDiagnose().diagnose(ScopeView("parent", {"prompts/system.md": b"system"}), report, ctx)
        self.assertEqual(diagnosis.parent_snapshot_id, "parent")
        self.assertIn("train answer", calls[0]["instruction"])
        self.assertNotIn("DO_NOT_INCLUDE", calls[0]["instruction"])
        self.assertEqual(len(artifacts), 1)

    def test_validation_feedback_is_rejected_before_model_call(self):
        model, calls = self.model()
        with self.assertRaises(ValueError):
            NativeDiagnose().diagnose(
                ScopeView("parent", {}),
                dict(split="val", snapshot_id="parent"),
                DiagnoseContext(call_id="one", config={}, model=model),
            )
        self.assertEqual(calls, [])
