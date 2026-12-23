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
    assert [c.args[0] for c in rt.call.call_args_list] == expected
    assert [c.kwargs["key"] for c in rt.call.call_args_list] == [f"attempt-0:{s}" for s in expected]
    assert rt.call.call_args_list[0].kwargs["stage_input"]["history"] == history
    assert rt.call.call_args_list[3].kwargs["stage_input"]["history"] == history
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
    rt.call.assert_not_called()
    rt.finish.assert_called_once_with(reason, ["root"] if complete else [])


def test_default_terminal_attempt_passes_history_to_next_attempt():
    rt = scripted_runtime(candidate=None)
    rt.max_attempts = 2
    event = dict(status="promoted", parent={"snapshot_id": "root"}, candidate={"snapshot_id": "prior"})
    rt.terminal.side_effect = [event, None, dict(status="no_change")]
    DefaultOrchestrator().run(SimpleNamespace(runtime=rt, root="root", config={}))
    rt.start.assert_called_once_with("attempt-1")
    first = rt.call.call_args_list[0].kwargs["stage_input"]
    assert first["attempt"] == "attempt-1"
    assert [v.snapshot_id for v in first["versions"]] == ["root", "prior"]
    assert first["history"][0].candidate_id == "prior"
    rt.finish.assert_called_once_with("attempt_limit", ["root", "prior"])


def test_default_budget_exception_finishes_without_later_calls():
    from corsi.substrate.metering.llm_meter import BudgetExhausted

    rt = scripted_runtime()
    rt.terminal.return_value = None
    rt.call.side_effect = BudgetExhausted("budget_exhausted")
    DefaultOrchestrator().run(SimpleNamespace(runtime=rt, root="root", config={}))
    assert rt.call.call_count == 1
    rt.finish.assert_called_once_with("budget_exhausted", ["root"])
    rt.gate_reports.assert_not_called()
    rt.fail.assert_not_called()
