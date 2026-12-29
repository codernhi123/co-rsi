# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Six operator implementations compose through the public contracts."""

from types import SimpleNamespace

import pytest

from corsi.contracts.interfaces import (
    DiagnoseOperator,
    FilterOperator,
    GateOperator,
    OptimizeOperator,
    RolloutOperator,
    SelectOperator,
)
from corsi.contracts.models import (
    AttemptStatus,
    AttemptSummary,
    Decision,
    DiagnosisReport,
    FileChange,
    OperatorContext,
    RolloutPlan,
    ScopeView,
    Selection,
    Stage,
    TrainTask,
    VersionSummary,
)
from corsi.contracts.validation import (
    InvalidOperatorOutput,
    validate_decision,
    validate_diagnosis,
    validate_gate_inputs,
    validate_optimize_result,
    validate_rollout_plan,
    validate_selection,
    validate_train_feedback,
)


class HistoryAwareSelect(SelectOperator):
    def select(self, versions, history, ctx):
        assert history[0].status == AttemptStatus.FAILED
        return Selection(versions[0].snapshot_id)


class FullRollout(RolloutOperator):
    def plan_rollout(self, parent, train_tasks, cached_results, ctx):
        return RolloutPlan(tuple(task.task_id for task in train_tasks))


class FeedbackDiagnose(DiagnoseOperator):
    def diagnose(self, parent, rollout, ctx):
        return DiagnosisReport(parent.snapshot_id, ctx.llm.ask(str(rollout["items"][0]["scores"])))


class RewriteOptimize(OptimizeOperator):
    def optimize(self, candidate, diagnosis, ctx):
        candidate.write_bytes("operator.py", b"def solve(): return 2\n")


class DiffFilter(FilterOperator):
    def check(self, parent, candidate, diff, rollout, ctx):
        return Decision(bool(diff), "candidate contains a change")


class ImprovementGate(GateOperator):
    def decide(self, candidate_val, parent_val, ctx):
        gain = candidate_val["metrics"]["score"] - parent_val["metrics"]["score"]
        return Decision(gain > 0, "compare scores on the same Gate tasks")


class RecordingCandidate:
    """Test-only file capability; it makes no substrate permission guarantee."""

    def __init__(self, files):
        self.files = dict(files)

    def list_paths(self):
        return tuple(self.files)

    def read_bytes(self, path):
        return self.files[path]

    def write_bytes(self, path, content):
        self.files[path] = content

    def delete(self, path):
        del self.files[path]


def test_six_operator_implementations_compose_through_the_contracts():
    ctx = OperatorContext(call_id="attempt")
    versions = (VersionSummary("parent", 0.0),)
    history = (AttemptSummary("old", "parent", "failed", AttemptStatus.FAILED, "exception", Stage.OPTIMIZE),)
    choice = validate_selection(HistoryAwareSelect().select(versions, history, ctx), versions)
    with pytest.raises(InvalidOperatorOutput):
        validate_selection(Selection(history[0].candidate_id), versions)

    tasks = (TrainTask("train-1", "check output"),)
    validate_rollout_plan(
        FullRollout().plan_rollout(versions[0], tasks, (), ctx),
        parent_id=choice.parent_id,
        train_task_ids=("train-1",),
    )
    from tests.support.evaluation import run, setup

    evaluator, _, _, _ = setup()
    feedback = run(evaluator, task_ids=("1",))
    feedback["snapshot_id"] = "parent"
    for item in feedback["items"]:
        item["snapshot_id"] = "parent"
    feedback = validate_train_feedback(feedback, parent_id="parent", conditions=feedback["conditions"])
    parent = ScopeView("parent", {"operator.py": b"def solve(): return 1\n"})
    diagnosis = validate_diagnosis(
        FeedbackDiagnose().diagnose(
            parent,
            feedback,
            OperatorContext(
                call_id="diagnose",
                llm=SimpleNamespace(ask=lambda _: "return value is wrong"),
            ),
        ),
        parent_id="parent",
    )
    workspace = RecordingCandidate(parent.files)
    validate_optimize_result(RewriteOptimize().optimize(workspace, diagnosis, OperatorContext(call_id="optimize")))
    assert workspace.files["operator.py"] == b"def solve(): return 2\n"
    assert parent.files["operator.py"] == b"def solve(): return 1\n"

    # These inputs stand in for substrate output; this test does not compute a diff.
    candidate = ScopeView("candidate", workspace.files)
    diff = (FileChange("operator.py", "modified"),)
    assert validate_decision(
        DiffFilter().check(parent, candidate, diff, feedback, OperatorContext(call_id="filter"))
    ).accepted

    import copy

    evaluator, _, _, _ = setup("val")
    parent_val = run(evaluator, split="val")
    parent_val["snapshot_id"] = "parent"
    for item in parent_val["items"]:
        item["snapshot_id"] = "parent"
    candidate_val = copy.deepcopy(parent_val)
    candidate_val["snapshot_id"] = "candidate"
    candidate_val["evaluation_id"] = "candidate-evaluation"
    for item in candidate_val["items"]:
        item["snapshot_id"] = "candidate"
        item["scores"]["score"] = 1.0
    candidate_val["metrics"]["score"] = 1.0
    gate_conditions = parent_val["conditions"]
    candidate_val, parent_val = validate_gate_inputs(
        candidate_val,
        parent_val,
        candidate_id="candidate",
        parent_id="parent",
        conditions=gate_conditions,
    )
    assert validate_decision(ImprovementGate().decide(candidate_val, parent_val, ctx)).accepted
