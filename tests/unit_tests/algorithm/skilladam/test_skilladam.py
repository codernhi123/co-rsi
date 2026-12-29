# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillAdam paired scoring and bounded patch contracts."""

import json

import pytest

from corsi.algorithm.skilladam.config import normalize_config, prepare
from corsi.algorithm.skilladam.operators.diagnose.memory import IssueTracker
from corsi.algorithm.skilladam.patch import apply
from corsi.algorithm.skilladam.policy import budget, verdict
from corsi.contracts.models import DiagnoseInput, OperatorContext, ScopeView
from corsi.substrate.configuration import ConfigurationError
from tests.support.worker_receipts import ReceiptModel


def _report(values, em, f1):
    return dict(
        conditions={"tasks": ["a", "b"], "metrics": {"correct": {"direction": "maximize"}, "f1": {"direction": "maximize"}}},
        items=[dict(task_id=task, repetition=0, scores={"correct": value}) for task, value in values],
        metrics={"correct": em, "f1": f1},
    )


def test_paired_variance_counts_rejected_edits_and_aligns_task_identity():
    config = normalize_config({})
    before = _report([("a", 0), ("b", 1)], 0.5, 0.5)
    after = _report([("b", 0), ("a", 1)], 0.5, 0.5)
    accepted, updated, _ = verdict(before, after, 0.0, config)
    assert not accepted
    assert updated == pytest.approx(0.2)
    assert budget(updated, config) == 1
    assert budget(0, config) == 4


@pytest.mark.parametrize(("em", "f1", "accepted"), [
    (0.54, 0.45, False), (0.46, 0.525, False), (0.54, 0.451, True), (0.461, 0.525, True),
])
def test_paper_gate_boundaries(em, f1, accepted):
    before = _report([("a", 0), ("b", 1)], 0.5, 0.5)
    after = _report([("a", 0), ("b", 1)], em, f1)
    assert verdict(before, after, 0.0, normalize_config({}))[0] is accepted


def test_custom_metric_and_gate():
    config = normalize_config({"variance_metric": "success_rate", "gate": {
        "success_rate": {"min_gain": 0.1, "max_drop": 0.05},
    }})
    before = dict(conditions={"metrics": {"success_rate": {"direction": "maximize"}}},
                  items=[dict(task_id="a", repetition=0, scores={"success_rate": 0.5})],
                  metrics={"success_rate": 0.5})
    after = dict(before, items=[dict(task_id="a", repetition=0, scores={"success_rate": 0.7})],
                 metrics={"success_rate": 0.7})
    accepted, _, gains = verdict(before, after, 0, config)
    assert accepted and gains["success_rate"] == pytest.approx(0.2)
    with pytest.raises(ConfigurationError, match="requires benchmark metrics"):
        verdict(before, after, 0, normalize_config({}))


def test_skilladam_rejects_incompatible_operator():
    operators = {
        "diagnose": {"module": "corsi.algorithm.skilladam.operators.diagnose.memory", "name": "IssueTracker"},
        "optimize": {"module": "corsi.orchestration.operator.optimize.direct_llm_patch", "name": "DirectLLMPatch"},
    }
    with pytest.raises(ConfigurationError, match="SkillAdam requires SkillProposal"):
        prepare({}, tasks=[], evaluation_options={}, operators=operators)


def test_patch_applies_only_to_the_selected_skill_and_honors_budget():
    path = "skills/example/SKILL.md"
    patch = (
        f"--- a/{path}\n+++ b/{path}\n"
        "@@ -1 +1 @@\n-old\n+new\n"
        "@@ -3 +3 @@\n-end\n+done\n"
    )
    assert apply("old\nkeep\nend\n", patch, path, 2) == "new\nkeep\ndone\n"
    with pytest.raises(ValueError, match="over-budget"):
        apply("old\nkeep\nend\n", patch, path, 1)
    with pytest.raises(ValueError, match="selected skill"):
        apply("old\nkeep\nend\n", patch, "skills/other/SKILL.md", 2)


@pytest.mark.parametrize(("reply", "updated", "error"), [
    ('[{"label":"context","status":"resolved"}]', True, None),
    ('```json\n[{"label":"context","status":"resolved"}]\n```', True, None),
    ('```\r\n[{"label":"context","status":"resolved"}]\r\n```', True, None),
    ("[]", False, None),
    ('{"label":"context"}', False, "Expected a JSON array"),
    ("not JSON", False, "Expecting value"),
])
def test_issue_tracker_records_malformed_replies(reply, updated, error):
    artifacts = {}
    ctx = OperatorContext(
        call_id="memory", llm=ReceiptModel(reply), record=artifacts.__setitem__,
    )
    req = DiagnoseInput(
        parent=ScopeView("parent", {}),
        rollout={"items": []},
        stage_notes={"memory": {"existing": {"status": "open"}}},
    )
    report = IssueTracker().run(req, ctx)
    memory = json.loads(report.summary)
    expected = {"existing": {"status": "open"}}
    if updated:
        expected["context"] = {"status": "resolved"}
    assert memory == expected
    assert artifacts["skilladam-memory-response"]["content"] == reply
    failure = artifacts.get("skilladam-memory-parse-error")
    if error:
        assert error in failure["reason"]
    else:
        assert failure is None


def test_skill_proposal_generic_edit_task_fallback():
    from corsi.algorithm.skilladam.operators.optimize.proposal import SkillProposal
    from corsi.contracts.models import EditTask

    path = "skills/example/SKILL.md"
    files = {path: b"old skill\n"}

    class _WS:
        parent_id = "root"

        @staticmethod
        def list_paths():
            return (path,)

        @staticmethod
        def access(p):
            return "editable" if p == path else "readonly"

        @staticmethod
        def read_bytes(p):
            return files[p]

        @staticmethod
        def write_bytes(p, data):
            files[p] = data

    reply = json.dumps({"operations": [{"op": "write", "path": path, "content": "updated skill\n"}]})
    ctx = OperatorContext(call_id="generic", config={}, llm=ReceiptModel(reply), record=lambda *_: None)
    receipt = SkillProposal().edit(
        _WS(), EditTask(focus_paths=(path,), instruction="Clarify the skill"), ctx
    )
    assert files[path] == b"updated skill\n"
    assert "Clarify" in receipt.summary
