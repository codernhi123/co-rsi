# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AHE stopping and last-retained selection, without protocol or storage emulation."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from corsi.algorithm.ahe import orchestrator

pytestmark = pytest.mark.unit


def test_ahe_stops_and_returns_last_retained(monkeypatch):
    baseline, stop, reason, steps = 0, None, "max_steps", 2
    rt = Mock(
        spec=[
            "evaluate",
            "config",
            "stop_reason",
            "version_state",
            "promote",
            "finish_selected",
            "import_round",
            "commit_round",
            "checkpoint_artifact",
            "rounds",
        ]
    )
    rt.config = {"primary_metric": "score"}
    rt.evaluate.return_value = {
        "evaluation_id": "ahe:baseline",
        "complete": True,
        "metrics": {"score": baseline},
        "conditions": {"metrics": {"score": {"direction": "maximize"}}},
    }
    rt.import_round.return_value = (0, None)
    rt.rounds.side_effect = lambda method, start, *, limit: iter(range(start, 2))
    rt.stop_reason.return_value = stop
    rt.version_state.return_value = {"current_version": "last" if steps else "root"}
    evidence = dict(effect="helpful", optimize_call="optimize-0", gate_call="gate-0")
    step = Mock(
        side_effect=[
            ("middle", {"metrics": {"score": 0.5}, "evaluation_id": "middle-train"}, evidence, []),
            ("last", {"metrics": {"score": 0.2}, "evaluation_id": "last-train"}, None, []),
        ]
    )
    monkeypatch.setattr(orchestrator, "_step", step)
    orchestrator.AHEOrchestrator().run(
        SimpleNamespace(runtime=rt, root="root", config={"target_score": 1})
    )
    assert step.call_count == steps
    if steps:
        assert step.call_args_list[1].args[3] == "middle"
        assert step.call_args_list[1].args[5] == evidence
    selected = "last" if steps else "root"
    rt.promote.assert_called_once_with(selected, key="ahe:promotion")
    assert rt.finish_selected.call_args.args == (reason, [selected], selected)


def test_ahe_incomplete_baseline_never_runs_step(monkeypatch):
    rt = Mock()
    rt.evaluate.return_value = {"complete": False}
    step = Mock()
    monkeypatch.setattr(orchestrator, "_step", step)
    with pytest.raises(ValueError, match="complete full Train"):
        orchestrator.AHEOrchestrator().run(SimpleNamespace(runtime=rt, root="root", config={}))
    step.assert_not_called()
    rt.promote.assert_not_called()


@pytest.mark.parametrize(
    "direction,initial,updated,threshold_case",
    [
        ("maximize", 0, 1, "baseline_equal"),
        ("minimize", 1, 0, "unmet"),
    ],
)
def test_primary_direction_threshold_uses_committed_score(monkeypatch, direction, initial, updated, threshold_case):
    runtime = Mock()
    runtime.config = {"primary_metric": "score"}
    runtime.import_round.return_value = (0, None)
    runtime.rounds.return_value = (0,)
    runtime.stop_reason.return_value = None
    runtime.evaluate.return_value = {
        "evaluation_id": "ahe:baseline",
        "complete": True,
        "metrics": {"score": initial},
        "conditions": {"metrics": {"score": {"direction": direction}}},
    }
    step = Mock(return_value=("edit", {"metrics": {"score": updated}, "evaluation_id": "changed"}, None, []))
    monkeypatch.setattr(orchestrator, "_step", step)
    target = {
        "baseline_equal": initial,
        "candidate_equal": updated,
        "unmet": updated + (1 if direction == "maximize" else -1),
    }[threshold_case]
    baseline_met = threshold_case == "baseline_equal"
    selected = "root" if baseline_met else "edit"
    runtime.version_state.return_value = {"current_version": selected}

    orchestrator.AHEOrchestrator().run(
        SimpleNamespace(runtime=runtime, root="root", config={"target_score": target})
    )

    runtime.evaluate.assert_called_once_with("ahe:baseline", "root", "train")
    assert step.call_count == (0 if baseline_met else 1)
    if not baseline_met:
        runtime.rounds.assert_called_once_with("ahe", 0, limit="run")
    assert runtime.commit_round.call_count == step.call_count
    reason = "max_steps" if threshold_case == "unmet" else "target_score"
    runtime.promote.assert_called_once_with(selected, key="ahe:promotion")
    runtime.finish_selected.assert_called_once_with(reason, [selected], selected)


def test_ahe_validation_selection_can_choose_middle_or_initial(monkeypatch):
    middle_val, selected = 0.8, "middle"
    rt = Mock()
    rt.config = {"primary_metric": "score"}
    rt.import_round.return_value = (0, None)
    rt.rounds.return_value = iter(range(2))
    rt.stop_reason.return_value = None
    rt.load_record.return_value = None
    conditions = {"metrics": {"score": {"direction": "maximize"}}}

    def report(version, score, complete=True):
        return dict(evaluation_id=version, complete=complete, metrics={"score": score}, conditions=conditions)

    rt.evaluate.side_effect = [
        report("train", 0.2),
        report("root-val", 0.5),
        report("middle-val", middle_val),
        report("last-val", 0.4),
    ]
    monkeypatch.setattr(
        orchestrator,
        "_step",
        Mock(
            side_effect=[
                ("middle", report("middle-train", 0.4), None, []),
                ("last", report("last-train", 0.6), None, []),
            ]
        ),
    )
    orchestrator.AHEOrchestrator().run(
        SimpleNamespace(
            runtime=rt,
            root="root",
            config={"target_score": 1, "select_on_validation": True},
        )
    )
    rt.promote.assert_called_once_with(selected, key="ahe:promotion")
    rt.finish_selected.assert_called_once_with("max_steps", ["root", "middle", "last"], selected)
    key, selection = rt.record.call_args.args
    assert [entry["snapshot_id"] for entry in selection["ranking"]][0] == selected
    rt.load_record.return_value = selection
    rt.evaluate.reset_mock()
    assert orchestrator._select_on_validation(rt, ["root", "middle", "last"], "score") == selected
    rt.load_record.assert_called_with(key)
    rt.evaluate.assert_not_called()


def test_ahe_timeout_skips_mutation_and_preserves_parent():
    from corsi.kernel.dispatch.worker import ExecutionFailed

    timeout = ExecutionFailed(
        dict(
            status="failed",
            failure_kind="SandboxError",
            reason="SandboxError: Sandbox execution deadline reached",
        )
    )
    report = dict(
        evaluation_id="baseline",
        complete=True,
        metrics=dict(correct=0.5),
        conditions=dict(tasks=[], metrics=dict(correct=dict(direction="maximize"))),
    )
    diagnosis = object()
    runtime = SimpleNamespace(
        config=dict(primary_metric="correct", run_seed=42),
        run_id="test",
        tasks=[],
        load_record=lambda _: None,
        start=Mock(),
        fail=Mock(),
        record=Mock(),
        evaluate=Mock(return_value=report),
        import_round=Mock(return_value=(0, None)),
        rounds=lambda method, start, *, limit: iter(range(start, 1)),
        commit_round=Mock(),
        stop_reason=Mock(return_value=None),
        version_state=Mock(return_value=dict(current_version="root")),
        promote=Mock(),
        finish_selected=Mock(),
        resolve_operators=Mock(return_value={"rollout": "rollout", "diagnose": "diagnose", "optimize": "optimize"}),
        operator_spec=lambda s: s,
        state=SimpleNamespace(view=lambda sid: sid),
        view=lambda sid: sid,
    )
    calls = []

    def compute(key, operator, *, request, **kwargs):
        calls.append(operator)
        if operator == "rollout":
            return report
        if operator == "diagnose":
            return diagnosis
        raise AssertionError(f"Unexpected compute operator: {operator}")

    def edit(key, parent, operator, *, request, **kwargs):
        calls.append(operator)
        assert request is diagnosis
        raise timeout

    runtime.compute = Mock(side_effect=compute)
    runtime.edit = Mock(side_effect=edit)
    runtime.rollout = Mock(return_value=SimpleNamespace(report=report))
    orchestrator.AHEOrchestrator().run(
        SimpleNamespace(runtime=runtime, root="root", config=dict(target_score=1))
    )
    assert calls == ["rollout", "diagnose", "optimize"]
    runtime.fail.assert_called_once_with("attempt-0", str(timeout))
    saved = runtime.record.call_args.args[1]
    assert (saved["current_version"], saved["evaluation_id"], saved["previous"]) == ("root", "baseline", None)
    runtime.finish_selected.assert_called_once_with("max_steps", ["root"], "root")
    cleanup = ExecutionFailed(
        dict(
            status="failed",
            failure_kind="SandboxError",
            reason="SandboxError: Sandbox cleanup is not confirmed",
        )
    )
    assert not cleanup.timed_out
