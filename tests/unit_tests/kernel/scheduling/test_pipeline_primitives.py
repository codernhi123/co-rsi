# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for native L0/L1 MultiCandidate pipelining and L2/L3 Search primitives."""

from __future__ import annotations

from concurrent.futures import CancelledError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from corsi.contracts.models import Decision, OperatorContext
from corsi.contracts.validation import InvalidEvaluationResult, InvalidOperatorOutput
from corsi.kernel.scheduling import Coordinator, ExecutionRequest
from corsi.kernel.state.journal import Journal
from corsi.orchestration.orchestrator.multi_candidate import MultiCandidateOrchestrator
from corsi.orchestration.runtime import BoundOperator, CallResult, OrchestrationRuntime
from corsi.orchestration.search import Search
from corsi.substrate.leasing import SqliteLedger
from corsi.substrate.storage.archive import Archive


def _make_tick_kernel(tmp_path: Path, *, with_ledger: bool = True, on_cancel=None):
    archive = Archive(tmp_path / "run", "run-test")
    journal = Journal(archive)
    ledger = SqliteLedger(archive.directory / "scheduling.sqlite3") if with_ledger else None

    def iterate(execution_id, *, ticks=1, result=None, cancelled=lambda: False, **_kwargs):
        try:
            for _ in range(ticks):
                if cancelled():
                    return {"status": "failed", "cancelled": True, "result": result}
                yield None
            return {"status": "completed", "result": result}
        finally:
            if cancelled() and on_cancel is not None:
                on_cancel(execution_id)

    kernel = SimpleNamespace(
        archive=archive,
        journal=journal,
        events=journal.events,
        scheduling_ledger=ledger,
        runtime_schema_version=1,
        stop_reason=lambda: None,
        checkpoint=lambda _label: None,
        executor=SimpleNamespace(iterate=iterate),
        operators={"select": {"module": "tests", "name": "Select"}},
        config={"operators": {"select": {"module": "tests", "name": "Select"}}, "max_retries": 0},
    )
    kernel.coordinator = Coordinator(
        kernel,
        scheduling={"quotas": {"search": {"frontier": 6}, "compute": {"slots": 6}}},
        ledger=ledger,
    )
    return kernel


class _FakeHandle:
    def __init__(self, key: str, stage: str, *, value=None, error: Exception | None = None):
        self.key = key
        self.stage = stage
        self._value = value
        self._error = error

    def result(self) -> CallResult:
        return CallResult(self.key, value=self._value, error=self._error)


class _PipelinedFakeRuntime:
    def __init__(
        self,
        *,
        fail_stage: dict[str, Exception] | None = None,
        reject_filter: set[str] | None = None,
        reject_gate: set[str] | None = None,
        no_change: set[str] | None = None,
        order_log: list[tuple[str, str]] | None = None,
        eval_parent_after_child: bool = False,
    ):
        self.operators = SimpleNamespace(
            optimize="opt_op",
            filter="flt_op",
            gate="gate_op",
            compares_candidate_values=lambda: False,
        )
        self.fail_stage = fail_stage or {}
        self.reject_filter = reject_filter or set()
        self.reject_gate = reject_gate or set()
        self.no_change = no_change or set()
        self.order_log = order_log if order_log is not None else []
        self.eval_parent_after_child = eval_parent_after_child
        self.terminals: dict[str, tuple[str, str]] = {}
        self.records: dict[str, object] = {}

    def start(self, attempt: str) -> None:
        self.order_log.append((attempt, "start"))

    def record(self, key: str, payload: object) -> object:
        self.records[key] = payload
        return payload

    def inherit(self, attempt: str, first: str, keys: tuple[str, ...]) -> None:
        pass

    def terminal(self, attempt: str):
        return self.terminals.get(attempt)

    def context(self, attempt: str):
        return OperatorContext(call_id=attempt)

    def record_candidate(self, attempt: str, parent: str, mutation: dict, rollout: object) -> None:
        self.order_log.append((attempt, "record_candidate"))

    def submit_call(self, op: str, *, key: str, stage_input: dict):
        attempt = stage_input["attempt"]
        if op == "opt_op":
            self.order_log.append((attempt, "optimize_submitted"))
            err = self.fail_stage.get(f"{attempt}:optimize")
            val = None if err else {"snapshot_id": None if attempt in self.no_change else f"snap-{attempt}"}
            return _FakeHandle(key, "optimize", value=val, error=err)
        if op == "flt_op":
            self.order_log.append((attempt, "filter_submitted"))
            err = self.fail_stage.get(f"{attempt}:filter")
            accepted = attempt not in self.reject_filter
            val = None if err else Decision(accepted, "filtered" if accepted else "bad_filter")
            return _FakeHandle(key, "filter", value=val, error=err)
        self.order_log.append((attempt, "gate_submitted"))
        err = self.fail_stage.get(f"{attempt}:gate")
        accepted = attempt not in self.reject_gate
        val = None if err else Decision(accepted, "promoted" if accepted else "regressed")
        return _FakeHandle(key, "gate", value=val, error=err)

    def submit_evaluation(self, eval_id: str, target: str, split: str, attempt: str | None = None):
        stage = "eval_parent" if eval_id.endswith(":parent-val") else "eval_child"
        who = attempt or eval_id
        self.order_log.append((who, f"{stage}_submitted"))
        err_key = "eval_parent" if stage == "eval_parent" else f"{attempt}:eval_child"
        err = self.fail_stage.get(err_key)
        val = None if err else {"conditions": ("c0",), "complete": True, "score": 1.0, "snapshot_id": target}
        return _FakeHandle(eval_id, stage, value=val, error=err)

    def wait_any(self, pending):
        if self.eval_parent_after_child:
            priority = ("filter", "eval_child", "eval_parent", "gate", "optimize")
        else:
            priority = ("eval_parent", "filter", "eval_child", "gate", "optimize")
        for stage in priority:
            for h in pending:
                if h.stage == stage:
                    return h
        return pending[0]

    def finish_attempt(self, attempt: str, status: str, reason: str, **_kwargs) -> None:
        assert attempt not in self.terminals, f"Duplicate terminal for {attempt}"
        self.terminals[attempt] = (status, reason)

    def conclude_gate(self, attempt: str, parent: str, candidate: str, decision, reports, *, accept: bool) -> None:
        assert attempt not in self.terminals, f"Duplicate terminal for {attempt}"
        self.terminals[attempt] = ("promoted" if accept else "rejected_gate", decision.reason)

    def fail(self, attempt: str, reason: str) -> None:
        assert isinstance(attempt, str)
        assert attempt not in self.terminals, f"Duplicate terminal for {attempt}"
        self.terminals[attempt] = ("failed", reason)


def test_l0_multi_candidate_default_pipeline_false_unaffected() -> None:
    rt = Mock()
    rt.operators = SimpleNamespace(
        compares_candidate_values=lambda: False,
        **{name: name for name in ("select", "rollout", "diagnose", "optimize", "filter", "gate")},
    )
    rt.context.return_value = OperatorContext(call_id="batch")
    rt.load_record.return_value = None
    rt.load_state.return_value = None
    rt.save_state.side_effect = lambda *, key, value: value
    rt.terminal.return_value = None
    rt.record.side_effect = lambda key, value: value
    rt.gate_reports.return_value = ({}, {})
    rt.result.side_effect = lambda key: {"snapshot_id": key.removesuffix(":optimize")}
    rt.call.side_effect = lambda op, *, key, stage_input: {
        "select": SimpleNamespace(parent_id="root"),
        "filter": SimpleNamespace(accepted=True),
        "gate": SimpleNamespace(accepted=True),
    }.get(op)

    attempts = MultiCandidateOrchestrator.round(rt, 0, ["root"], [], {"candidate_count": 2, "pipeline": False})
    assert attempts == ["attempt-0-candidate-0", "attempt-0-candidate-1"]
    rt.submit_call.assert_not_called()
    rt.submit_evaluation.assert_not_called()
    rt.checkpoint.assert_called_once_with("multi_candidate:generated")


def test_l1_pipelined_round_streaming_overlap_and_all_failure_paths(monkeypatch) -> None:
    monkeypatch.setattr(
        "corsi.contracts.validation.validate_gate_inputs", lambda child, parent_rep, **k: (child, parent_rep)
    )

    # 1. Streaming overlap + mixed outcomes (no_change, rejected_filter, rejected_gate, promoted)
    order_log: list[tuple[str, str]] = []
    rt = _PipelinedFakeRuntime(
        no_change={"cand-0"},
        reject_filter={"cand-1"},
        reject_gate={"cand-2"},
        order_log=order_log,
    )
    attempts = ["cand-0", "cand-1", "cand-2", "cand-3"]
    MultiCandidateOrchestrator._run_pipelined_round(
        rt, "r0", attempts, "cand-0", "snap-root", {"diag": True}, {"rollout": True}, []
    )
    assert rt.terminals == {
        "cand-0": ("no_change", "No actual diff"),
        "cand-1": ("rejected_filter", "bad_filter"),
        "cand-2": ("rejected_gate", "regressed"),
        "cand-3": ("promoted", "promoted"),
    }
    assert rt.records["r0:finished"] == {"attempts": attempts}

    # 2. Failure paths across optimize, filter, eval_child, and gate
    rt_failures = _PipelinedFakeRuntime(
        fail_stage={
            "cand-opt:optimize": InvalidOperatorOutput("opt boom"),
            "cand-flt:filter": InvalidOperatorOutput("filter boom"),
            "cand-eval:eval_child": InvalidEvaluationResult("child eval boom"),
            "cand-gate:gate": InvalidOperatorOutput("gate boom"),
        }
    )
    fail_attempts = ["cand-opt", "cand-flt", "cand-eval", "cand-gate", "cand-ok"]
    MultiCandidateOrchestrator._run_pipelined_round(
        rt_failures, "r1", fail_attempts, "cand-opt", "snap-root", {"diag": True}, {"rollout": True}, []
    )
    assert rt_failures.terminals == {
        "cand-opt": ("failed", "opt boom"),
        "cand-flt": ("failed", "filter boom"),
        "cand-eval": ("failed", "child eval boom"),
        "cand-gate": ("failed", "gate boom"),
        "cand-ok": ("promoted", "promoted"),
    }

    # 3. eval_parent failure fails both waiting_parent AND late eval_child completions without double-failing first!
    rt_parent_fail = _PipelinedFakeRuntime(
        reject_filter={"cand-0"},
        fail_stage={"eval_parent": InvalidEvaluationResult("parent val crashed")},
        eval_parent_after_child=True,
    )
    MultiCandidateOrchestrator._run_pipelined_round(
        rt_parent_fail,
        "r2",
        ["cand-0", "cand-1", "cand-2"],
        "cand-0",
        "snap-root",
        {"diag": True},
        {"rollout": True},
        [],
    )
    assert rt_parent_fail.terminals == {
        "cand-0": ("rejected_filter", "bad_filter"),
        "cand-1": ("failed", "parent val crashed"),
        "cand-2": ("failed", "parent val crashed"),
    }


def _make_search(kernel, name: str, initial, *, window_size=None, max_staleness=None, exec_tag: str = "0"):
    open_streams: set[str] = set()
    rt = SimpleNamespace(
        operators=SimpleNamespace(
            select=BoundOperator("select", lambda x: (x["attempt"], [x], None), lambda v, _i: v)
        ),
        wait_any=kernel.coordinator.wait_any,
        cancel=kernel.coordinator.cancel,
    )

    def submit_call(operator, *, key, stage_input, settle_cancelled=False):
        ticks = stage_input.get("ticks", 1)
        exec_id = f"{key}:{exec_tag}"

        def steps():
            rep = yield ExecutionRequest((exec_id,), {"ticks": ticks})
            if isinstance(rep, dict) and rep.get("cancelled"):
                raise CancelledError(key)
            return CallResult(key, value={"choice": stage_input.get("value", key)})

        return kernel.coordinator.submit(key, steps, settle_cancelled=settle_cancelled)

    return Search(
        rt,
        name,
        initial,
        kernel=kernel,
        open_streams=open_streams,
        submit_call=submit_call,
        submit_evaluation=lambda *a, **k: None,
        window_size=window_size,
        max_staleness=max_staleness,
    )


def _call_req(key: str, *, ticks: int = 1, value=None, parent_generation: int | None = None):
    req = {
        "kind": "call",
        "key": key,
        "operator": "select",
        "stage_input": {"attempt": "attempt-0", "ticks": ticks, "value": value or key},
    }
    if parent_generation is not None:
        req["parent_generation"] = parent_generation
    return req


def test_l2_search_max_staleness_proactive_cancel_and_sqlite_replay(tmp_path: Path) -> None:
    cancelled_execs: list[str] = []
    kernel1 = _make_tick_kernel(tmp_path, on_cancel=cancelled_execs.append)
    initial = [
        _call_req("b0", ticks=1),
        _call_req("b1", ticks=10),
        _call_req("b2", ticks=2),
        _call_req("b3", ticks=4),
    ]
    search1 = _make_search(kernel1, "l2", initial, window_size=3, max_staleness=1, exec_tag="0")
    assert search1.pending == ("b0", "b1", "b2")

    # b0 completes first -> champion advances to gen 1, b3 enters active window at gen 1
    completed0 = search1.wait_completed()
    assert [row.key for row in completed0] == ["b0"]
    search1.commit(state={"best": "b0"}, champion_advanced=True)
    assert search1.champion_generation == 1
    assert set(search1.pending) == {"b1", "b2", "b3"}

    # b2 completes next -> champion advances to gen 2 -> b1 (gen 0, lag 2 > max_staleness=1) is cancelled!
    # b3 (gen 1) has lag 1 <= 1 so it stays pending!
    completed1 = search1.wait_completed()
    assert [row.key for row in completed1] == ["b2"]
    search1.commit(state={"best": "b2"}, champion_advanced=True)
    assert search1.champion_generation == 2
    assert search1.pending == ("b3",)

    # Verify SQLite single-source-of-truth: no primary decision in Journal, only read-only audit event!
    assert kernel1.journal.get(f"{search1._prefix}:decision:0") is None
    assert kernel1.journal.get(f"{search1._prefix}:decision:1") is None
    assert kernel1.archive.get(f"search_decision:{search1._prefix}:0") is not None
    decisions = kernel1.scheduling_ledger.load_decisions(search1._prefix)
    assert len(decisions) == 2
    assert decisions[0]["champion_generation"] == 1
    assert decisions[1]["champion_generation"] == 2
    assert decisions[1]["cancelled"] == ["b1"]
    search1.drain_cancelled()
    assert any(exec_id.endswith(":b1:0") for exec_id in cancelled_execs)

    # Simulate crash recovery on fresh kernel/Coordinator reading purely from SQLite decision_records
    kernel1.coordinator.close()
    kernel1.scheduling_ledger.close()

    kernel2 = _make_tick_kernel(tmp_path)
    search2 = _make_search(kernel2, "l2", initial, window_size=3, max_staleness=1, exec_tag="1")
    assert search2.index == 2
    assert search2.champion_generation == 2
    assert search2.state == {"best": "b2"}
    assert search2.pending == ("b3",)
    done = search2.wait_completed()
    assert [row.key for row in done] == ["b3"]
    search2.commit(state={"best": "b2", "done": True})
    assert not search2.pending
    search2.drain_cancelled()
    kernel2.scheduling_ledger.close()


def test_l2_search_legacy_journal_bootstrap(tmp_path: Path) -> None:
    # Phase A: Create an archive using legacy Journal-only Search (scheduling_ledger=None)
    legacy_kernel = _make_tick_kernel(tmp_path, with_ledger=False)
    initial = [_call_req("a", ticks=1)]
    legacy_search = _make_search(legacy_kernel, "legacy", initial)
    assert [row.key for row in legacy_search.wait_completed()] == ["a"]
    legacy_search.commit(state={"step": 1}, successors=[_call_req("b", ticks=1)])
    assert legacy_kernel.journal.get(f"{legacy_search._prefix}:decision:0") is not None

    # Phase B: Reopen with active SqliteLedger -> Search.__init__ bootstraps Journal decisions into SQLite once
    new_kernel = _make_tick_kernel(tmp_path, with_ledger=True)
    resumed = _make_search(new_kernel, "legacy", initial)
    assert resumed.index == 1
    assert resumed.state == {"step": 1}
    assert resumed.pending == ("b",)
    bootstrapped = new_kernel.scheduling_ledger.load_decisions(resumed._prefix)
    assert len(bootstrapped) == 1
    assert bootstrapped[0]["consumed"] == ["a"]

    assert [row.key for row in resumed.wait_completed()] == ["b"]
    resumed.commit(state={"step": 2})
    assert len(new_kernel.scheduling_ledger.load_decisions(resumed._prefix)) == 2
    assert new_kernel.journal.get(f"{resumed._prefix}:decision:1") is None
    new_kernel.scheduling_ledger.close()


def test_l3_search_early_stop_cancel_and_drain(tmp_path: Path) -> None:
    cancelled_execs: list[str] = []
    kernel = _make_tick_kernel(tmp_path, on_cancel=cancelled_execs.append)
    initial = [
        _call_req("fast-winner", ticks=1),
        _call_req("slow-loser-1", ticks=20),
        _call_req("slow-loser-2", ticks=20),
    ]
    search = _make_search(kernel, "l3", initial)
    completed = search.wait_completed()
    assert [row.key for row in completed] == ["fast-winner"]

    search.commit(state={"winner": "fast-winner"}, cancel=["slow-loser-1", "slow-loser-2"])
    assert not search.pending
    search.drain_cancelled()
    assert sorted(exec_id.rsplit(":", 2)[1] for exec_id in cancelled_execs) == ["slow-loser-1", "slow-loser-2"]
    decisions = kernel.scheduling_ledger.load_decisions(search._prefix)
    assert decisions[0]["cancelled"] == ["slow-loser-1", "slow-loser-2"]
    kernel.scheduling_ledger.close()


def test_runtime_search_rejects_invalid_l2_params(tmp_path: Path) -> None:
    kernel = _make_tick_kernel(tmp_path)
    runtime = OrchestrationRuntime(kernel)
    with pytest.raises(ValueError, match="window_size"):
        runtime.search("bad-win", [], window_size=0)
    with pytest.raises(ValueError, match="max_staleness"):
        runtime.search("bad-stale", [], max_staleness=-1)
    stream = runtime.search("ok", [], window_size=2, max_staleness=1)
    assert stream.window_size == 2
    assert stream.max_staleness == 1
    assert stream.champion_generation == 0
    kernel.scheduling_ledger.close()
