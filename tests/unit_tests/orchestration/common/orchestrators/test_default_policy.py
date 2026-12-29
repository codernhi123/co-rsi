# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Policy boundaries of the default serial orchestrator."""

from types import SimpleNamespace

import pytest

from corsi.orchestration.orchestrator.default import DefaultOrchestrator
from tests.unit_tests.orchestration.orchestration_script import scripted_runtime

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "candidate,guard,gate,expected",
    [
        ("child", False, True, ["select", "rollout", "diagnose", "optimize", "filter"]),
        ("child", True, True, ["select", "rollout", "diagnose", "optimize", "filter", "gate"]),
    ],
)
def test_default_attempt_stops_at_decision(candidate, guard, gate, expected):
    rt = scripted_runtime(candidate=candidate, guard=guard, gate=gate)
    history = (object(),)
    DefaultOrchestrator().attempt(rt, "attempt-0", ["root"], history)
    compute_slots = [c.kwargs["slot"] for c in rt.compute.call_args_list]
    edit_slots = [c.kwargs["slot"] for c in rt.edit.call_args_list]
    assert set(compute_slots + edit_slots) == set(expected)
    assert rt.compute.call_args_list[0].kwargs["request"].history == history
    assert "extra_inputs" not in rt.edit.call_args_list[0].kwargs
    if candidate is None or not guard:
        rt.gate_reports.assert_not_called()
        rt.conclude_gate.assert_not_called()
        assert rt.finish_attempt.call_args.args[1] == ("no_change" if candidate is None else "rejected_filter")
    else:
        assert rt.conclude_gate.call_args.kwargs["accept"] is gate
        assert rt.conclude_gate.call_args.args[-1] == tuple(reversed(rt.gate_reports.return_value))


@pytest.mark.parametrize(
    "complete,stop,reason",
    [
        (False, None, "baseline_failed"),
        (True, "budget_exhausted", "budget_exhausted"),
    ],
)
def test_default_baseline_and_budget(complete, stop, reason):
    rt = scripted_runtime()
    rt.evaluate.return_value = {"complete": complete}
    rt.stop_reason.return_value = stop
    rt.terminal.return_value = None
    DefaultOrchestrator().run(SimpleNamespace(runtime=rt, root="root", config={}))
    rt.compute.assert_not_called()
    rt.edit.assert_not_called()
    rt.finish.assert_called_once_with(reason, ["root"] if complete else [])


def test_default_terminal_attempt_passes_history_to_next_attempt():
    rt = scripted_runtime(candidate=None)
    rt.max_attempts = 2
    event = dict(status="promoted", parent={"snapshot_id": "root"}, candidate={"snapshot_id": "prior"})
    rt.terminal.side_effect = [event, None, dict(status="no_change")]
    DefaultOrchestrator().run(SimpleNamespace(runtime=rt, root="root", config={}))
    rt.start.assert_called_once_with("attempt-1")
    first = rt.compute.call_args_list[0]
    assert first.args[0] == "attempt-1:select"
    assert [v.snapshot_id for v in first.kwargs["request"].versions] == ["root", "prior"]
    assert first.kwargs["request"].history[0].candidate_id == "prior"
    rt.finish.assert_called_once_with("attempt_limit", ["root", "prior"])


def test_default_budget_exception_finishes_without_later_calls():
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    rt = scripted_runtime()
    rt.terminal.return_value = None
    rt.compute.side_effect = BudgetExhausted("budget_exhausted")
    DefaultOrchestrator().run(SimpleNamespace(runtime=rt, root="root", config={}))
    assert rt.compute.call_count == 1
    rt.edit.assert_not_called()
    rt.finish.assert_called_once_with("budget_exhausted", ["root"])
    rt.gate_reports.assert_not_called()
    rt.fail.assert_not_called()
