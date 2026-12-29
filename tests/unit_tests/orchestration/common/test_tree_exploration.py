# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Module contracts for tree selection and barriers; no model/target execution."""

import json
from types import SimpleNamespace

import pytest

from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import (
    Decision,
    DiagnosisReport,
    OperatorContext,
    ParentSelection,
    RolloutPlan,
    ScopeView,
    VersionSummary,
)
from corsi.contracts.validation import InvalidOperatorOutput, validate_selection
from corsi.orchestration.operator._agent_workspace import AgentWorkspaceRunner
from corsi.orchestration.operator.select.agent_tree_selector import AgentTreeSelector
from corsi.orchestration.orchestrator.tree_exploration import Orchestrator, normalize_config, validate_loop
from tests.support.rollout_report import report


def test_frontier_eligibility_and_bootstrap():
    ids, pool, valid = ("a", "a", "a", "a"), ["a", "b"], False
    value = ParentSelection(ids, ("potential",) * 4)
    versions = tuple(VersionSummary(p) for p in pool)
    if valid:
        assert validate_selection(value, versions, count=4) == value
    else:
        with pytest.raises(InvalidOperatorOutput):
            validate_selection(value, versions, count=4)


def test_selector_reads_tree_and_delivers_rationales(monkeypatch):
    records, seen = {}, {}

    def deliver(self, owner, workspace, diagnosis, ctx, **kwargs):
        seen.update(json.loads(workspace.files["context/evolution-tree.json"]))
        assert workspace.access("context/evolution-tree.json") == "readonly"
        workspace.write_bytes(
            workspace.report_path,
            json.dumps({"parents": [{"snapshot_id": p, "reason": "under-explored branch"} for p in "abcd"]}).encode(),
        )

    monkeypatch.setattr(AgentWorkspaceRunner, "execute", deliver)
    selector = AgentTreeSelector(count=4)
    assert not isinstance(selector, OptimizeOperator)
    value = selector.select(
        tuple(VersionSummary(p, 1) for p in "abcd"),
        (),
        OperatorContext(
            call_id="select",
            config={"direction": "maximize"},
            record=records.__setitem__,
        ),
        evolution_tree={"revision": "r", "nodes": []},
    )
    assert value.parent_ids == tuple("abcd")
    assert seen["evolution_tree"]["revision"] == "r"
    assert records["parent-selection"]["tree_revision"] == "r"


def test_selector_rejects_invalid_deliveries(monkeypatch):
    delivery = b'{"parents":[{"snapshot_id":"x","reason":"new"}]}'
    monkeypatch.setattr(AgentWorkspaceRunner, "execute", lambda s, o, w, d, c, **kw: w.write_bytes(w.report_path, delivery))
    with pytest.raises(InvalidOperatorOutput):
        AgentTreeSelector(count=1).select(
            (VersionSummary("a"),),
            (),
            OperatorContext(call_id="select", record=lambda *a: None),
            evolution_tree={"revision": "r"},
        )


class Runtime:
    """Independent phase oracle, not a kernel run or end-to-end experiment."""

    def __init__(self, fail_stage=None):
        self.records, self.ends, self.calls = {}, {}, []
        self.state = SimpleNamespace(
            view=lambda sid: ScopeView(sid, {}),
            diff=lambda cand, against=None: SimpleNamespace(files=()),
        )
        self.fail_stage = fail_stage

    @staticmethod
    def operator_spec(slot):
        return slot

    @staticmethod
    def view(snapshot_id):
        return snapshot_id

    def load_record(self, key):
        return self.records.get(key)

    @staticmethod
    def artifact(key, name, **kw):
        return {"text": "invalid joint JSON"}

    def record(self, key, value):
        if key in self.records:
            assert self.records[key] == value
        self.records[key] = value
        return value

    @staticmethod
    def version_state():
        return {"population": list("abcd")}

    @staticmethod
    def evolution_tree():
        return {"revision": "r", "nodes": []}

    def start(self, attempt, **kw):
        pass

    @staticmethod
    def context(attempt):
        return OperatorContext(call_id=attempt, config={"direction": "maximize"})

    @staticmethod
    def versions(ids):
        return tuple(VersionSummary(p, 2 if p.startswith("c-") else 1) for p in ids)

    def compute(self, key, stage, *, request, **kw):
        self.calls.append(stage)
        if stage == "select":
            assert request.evolution_tree["revision"] == "r"
            return ParentSelection(tuple("abcd"), ("potential",) * 4)
        if stage == "diagnose":
            assert len(request.joint_branches) == 4
            assert [b["parent"] for b in request.joint_branches] == list("abcd")
            if self.fail_stage == "diagnose":
                raise InvalidOperatorOutput("invalid joint delivery")
            plan = dict(
                format="joint-diagnosis-v1",
                comparison="Compare mechanisms across a, b, c, d",
                directions=[
                    dict(
                        branch_slot=i,
                        parent_snapshot_id=p,
                        direction="direction-" + p,
                        rationale="complementary " + p,
                        verification_plan="compile and full public correctness",
                    )
                    for i, p in enumerate("abcd")
                ],
            )
            return DiagnosisReport("a", plan["comparison"], plan=json.dumps(plan))
        return Decision(True, "correct")

    def record_result(self, attempt, stage, result):
        assert stage == "diagnose"
        parent = "abcd"[int(attempt.rsplit("-", 1)[-1])]
        assert result.parent_snapshot_id == parent
        assert "direction-" + parent in result.summary
        self.record(attempt + ":diagnose", result)

    def terminal(self, attempt):
        return self.ends.get(attempt)

    def finish_attempt(self, attempt, status, reason, **kw):
        if status == "no_change":
            assert kw.get("parent")
        self.ends[attempt] = status

    def fail(self, attempt, reason):
        self.ends[attempt] = "failed"

    @staticmethod
    def rollout_input(attempt, parent, ctx):
        return dict(tasks=(), cached=())

    def map_ops(self, batch_key, specs, *, max_concurrency):
        stage = batch_key.rsplit(":", 1)[-1]
        self.calls.append(stage)
        assert max_concurrency == 4
        result = []
        for i, spec in enumerate(specs):
            attempt = spec.key.split(":", 1)[0]
            slot_idx = int(attempt.rsplit("-", 1)[-1])
            failed = stage == self.fail_stage and i == 0
            if stage == "optimize":
                assert spec.request.stage_notes["branch_slot"] == slot_idx
                assert spec.request.evolution_tree["revision"] == "r"
                assert "direction-" + spec.base_snapshot_id in spec.request.instruction
                assert len(spec.request.stage_notes["joint_directions"]) == 4
            elif stage == "filter":
                assert spec.key == f"attempt-0-branch-{slot_idx}:filter"
                assert isinstance(spec.request.tool_artifacts, tuple)
            elif stage == "rollout":
                assert spec.key == f"attempt-0-branch-{slot_idx}:rollout"
            parent_id = spec.base_snapshot_id if stage == "optimize" else getattr(spec.request, "parent_id", None)
            if parent_id is None and hasattr(spec.request, "parent"):
                parent_id = spec.request.parent
            if stage == "rollout":
                value = RolloutPlan(("t0", "t1"))
            elif stage == "diagnose":
                value = DiagnosisReport(parent_id, "direction")
            elif stage == "optimize":
                value = (
                    SimpleNamespace(snapshot_id="c-" + spec.base_snapshot_id),
                    SimpleNamespace(tool_artifacts=()),
                )
            else:
                value = Decision(True, "valid")
            result.append(
                SimpleNamespace(failed=failed, error=ValueError("branch failure") if failed else None, value=value)
            )
        return result

    def record_candidate(self, *args):
        pass

    def evaluate_many(self, requests, *, parallelism):
        split = requests[0]["split"]
        assert self.calls[-1] == ("rollout" if split == "train" else "filter")
        self.calls.append("train-score" if split == "train" else "score")
        assert parallelism == (4 if split == "train" else 1)
        if split == "val":
            for parent, child in zip(requests[::2], requests[1::2], strict=False):
                assert parent["dispatch_group"] == child["dispatch_group"]
        return [report(r["snapshot_id"], split=split) for r in requests]

    @staticmethod
    def evaluation_report(key):
        return report("root", split="val")

    def commit_evolution_round(self, key, entries, *, attempts, selected):
        self.calls.append("commit")
        assert len(entries) == (0 if self.fail_stage in ("diagnose", "rollout") else 3 if self.fail_stage else 4)
        assert len(attempts) == 4
        if self.fail_stage not in ("diagnose", "rollout"):
            assert selected.startswith("c-")
        return self.record(f"evolution-round:{key}:commit", {"attempts": attempts, "selected": selected})


def test_round_barriers_multiple_parents_partial_failure_and_replay():
    failure = None
    runtime = Runtime(failure)
    result = Orchestrator().round(runtime, 0, [], normalize_config({}))
    expected = ["select", "rollout", "train-score", "diagnose", "optimize", "filter"]
    if failure == "diagnose":
        expected.insert(4, "diagnose")
    if failure != "diagnose":
        expected.append("score")
    assert runtime.calls[: len(expected)] == expected
    assert runtime.calls[-1] == "commit"
    assert runtime.calls.count("diagnose") == (2 if failure == "diagnose" else 1)
    before = list(runtime.calls)
    assert Orchestrator().round(runtime, 0, [], normalize_config({})) == result
    assert runtime.calls == before


def test_missing_parent_feedback_prevents_partial_joint_diagnosis():
    runtime = Runtime("rollout")
    Orchestrator().round(runtime, 0, [], normalize_config({}))
    assert "diagnose" not in runtime.calls and "score" not in runtime.calls
    assert all(runtime.ends[f"attempt-0-branch-{i}"] == "failed" for i in range(4))


def test_joint_round_recovery_keeps_original_selection_scores(monkeypatch):
    runtime = Runtime()
    original_map = runtime.map_ops

    def interrupt(batch_key, specs, **kw):
        if batch_key.endswith(":optimize"):
            raise OSError("interrupted after joint diagnosis")
        return original_map(batch_key, specs, **kw)

    monkeypatch.setattr(runtime, "map_ops", interrupt)
    with pytest.raises(OSError):
        Orchestrator().round(runtime, 0, [], normalize_config({}))
    original_compute = runtime.compute

    def compute(key, stage, **kw):
        if stage == "select":
            assert all(v.val_score == 1 for v in kw["request"].versions)
        return original_compute(key, stage, **kw)

    monkeypatch.setattr(runtime, "compute", compute)
    monkeypatch.setattr(
        runtime, "versions", lambda ids: tuple(VersionSummary(p, 100 if p.startswith("c-") else 99) for p in ids)
    )
    monkeypatch.setattr(runtime, "map_ops", original_map)
    Orchestrator().round(runtime, 0, [], normalize_config({}))


def test_scheduling_validation():
    with pytest.raises(ValueError):
        validate_loop(
            normalize_config({}),
            {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}}},
        )
    validate_loop(
        normalize_config({}),
        {"scheduling": {"quotas": {"search": {"frontier": 4}, "compute": {"slots": 4}}}},
    )
    with pytest.raises(ValueError):
        validate_loop(
            normalize_config({"evaluation_workers": 5}),
            {"scheduling": {"quotas": {"search": {"frontier": 4}, "compute": {"slots": 4}}}},
        )
