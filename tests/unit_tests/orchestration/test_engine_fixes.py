# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Targeted regression tests for Slice B core engine bug fixes."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from corsi.contracts.interfaces import InvalidInsightError, StatePermissionError
from corsi.contracts.models import (
    DiagnosisReport,
    EditTask,
    FileState,
    Insight,
    OpSpec,
    ScopeSpec,
    ScopeView,
    Snapshot,
)
from corsi.contracts.validation import (
    InvalidEvaluationResult,
    InvalidOperatorOutput,
    OperatorConfigurationError,
)
from corsi.kernel.dispatch.worker import ExecutionFailed, ExecutionUncertain
from corsi.kernel.hooks import GovernanceHooks
from corsi.orchestration.capabilities import (
    _build_operator_context,
    _build_subprocess_model_config,
    in_parallel_batch,
    infer_role,
)
from corsi.orchestration.engine.batch import run_map_ops
from corsi.orchestration.engine.call_records import _DETERMINISTIC_CALL_ERRORS, _replay_terminal_failure
from corsi.orchestration.engine.compute import run_compute
from corsi.orchestration.engine.dispatch import _BUSINESS_FAILURES, _is_work_started
from corsi.orchestration.engine.edit import run_edit, run_edit_steps
from corsi.orchestration.engine.filters import _run_filter_sequence
from corsi.orchestration.engine.scoped import ScopedRuntime
from corsi.orchestration.engine.subprocess_common import _raise_subprocess_failure
from corsi.orchestration.engine.subprocess_edit import _prepare_edit_exec
from corsi.orchestration.operator.diagnose.llm_diagnoser import _query_state_history
from corsi.orchestration.operator.gate.agent_gate import AgentGate
from corsi.orchestration.operator.select.agent_tree_selector import AgentTreeSelector
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import ScopeViolation


class _MemJournal:
    def __init__(self, initial: dict | None = None):
        self.data = dict(initial or {})

    def get(self, key: str):
        return self.data.get(key)

    def put(self, key: str, value):
        self.data[key] = value


class _DummyRunState:
    def __init__(self, fail_insight: bool = False):
        self.slot_states: list[tuple[str, str, object]] = []
        self.insights_calls: list[tuple[str, tuple[Insight, ...], bool]] = []
        self.fail_insight = fail_insight

    def view_for(self, role: str):
        return SimpleNamespace(role=role)

    def load_slot_state(self, slot: str, revision: int = 0):
        return None

    def save_slot_state(self, slot: str, key: str, state: object, revision: int = 0):
        self.slot_states.append((slot, key, state))

    def append_insights(self, key: str, insights: tuple[Insight, ...], *, writer_allowed: bool):
        self.insights_calls.append((key, insights, writer_allowed))
        if self.fail_insight:
            raise InvalidInsightError("bad insight")

    def has_record(self, snapshot_id: str) -> bool:
        return False


def _make_kernel(*, journal=None, run_state=None, model_fn=None, model=None, scope=None, operators=None):
    return SimpleNamespace(
        journal=journal if journal is not None else _MemJournal(),
        archive=SimpleNamespace(run_id="run-1", directory=Path("/tmp/nonexistent-archive"), get=lambda _k: None),
        events=None,
        config={"run_seed": 42, "direction": "maximize"},
        hooks=GovernanceHooks(default_timeout=10.0),
        run_state=run_state if run_state is not None else _DummyRunState(),
        scope=scope if scope is not None else ScopeGuard(ScopeSpec(("src/**",))),
        operators=dict(operators or {}),
        model=model,
        _model_configuration=model_fn,
        active_stage="select",
    )


@pytest.mark.parametrize(
    "written_key",
    [
        "attempt-0:diagnose",
        "call:attempt-0:diagnose:identity",
        "call:attempt-0:diagnose:terminal",
    ],
)
def test_is_work_started_checks_real_journal_keys(written_key: str):
    journal = _MemJournal({written_key: {"status": "ok"}})
    kernel = _make_kernel(journal=journal)
    kernel.executor = SimpleNamespace(recover=lambda _eid: None)
    assert _is_work_started(kernel, "attempt-0:diagnose", {"kind": "compute"}) is True


def test_is_work_started_ignores_legacy_prim_key():
    journal = _MemJournal({"prim:compute:attempt-0:diagnose": {"started": True}})
    kernel = _make_kernel(journal=journal)
    kernel.executor = SimpleNamespace(recover=lambda _eid: None)
    assert _is_work_started(kernel, "attempt-0:diagnose", {"kind": "compute"}) is False


def test_run_edit_and_steps_run_cleanup_callbacks_on_non_deterministic_error(monkeypatch):
    cleaned: list[str] = []

    def _boom_exec(*_args, cleanup_out=None, **_kwargs):
        if cleanup_out is not None:
            def _failing():
                cleaned.append("failing")
                raise RuntimeError("cleanup boom")

            def _ok():
                cleaned.append("ok")

            cleanup_out.extend([_failing, _ok])
        raise BudgetExhausted("budget_exhausted")
        yield  # pragma: no cover

    monkeypatch.setattr(
        "corsi.orchestration.engine.edit.execute_edit_subprocess_steps",
        _boom_exec,
    )

    class _SubprocessEditor:
        execution_mode = "subprocess"
        required_capabilities = ()

    kernel = _make_kernel(
        operators={
            "optimize": {
                "module": _SubprocessEditor.__module__,
                "name": _SubprocessEditor.__qualname__,
            }
        }
    )
    kernel.snapshots = SimpleNamespace(
        load=lambda sid: Snapshot(sid, None, sid, {"src/a.py": FileState(b"x")}),
    )
    req = EditTask(instruction="edit", focus_paths=("src/a.py",))

    with pytest.raises(BudgetExhausted):
        run_edit(kernel, "k1", "s0", _SubprocessEditor(), request=req)
    assert cleaned == ["failing", "ok"]

    cleaned.clear()
    gen = run_edit_steps(kernel, "k2", "s0", _SubprocessEditor(), request=req)
    with pytest.raises(BudgetExhausted):
        next(gen)
    assert cleaned == ["failing", "ok"]


def test_run_edit_steps_preserves_cleanup_callbacks_on_mid_finalize_interrupt(monkeypatch):
    cleaned: list[str] = []

    def _ok_exec(*_args, cleanup_out=None, **_kwargs):
        if cleanup_out is not None:
            cleanup_out.append(lambda: cleaned.append("cleaned"))
        return SimpleNamespace(snapshot=None), SimpleNamespace(summary="ok")
        yield  # pragma: no cover

    def _interrupt(*_args, **_kwargs):
        raise RuntimeError("interrupted")

    monkeypatch.setattr(
        "corsi.orchestration.engine.edit.execute_edit_subprocess_steps",
        _ok_exec,
    )
    monkeypatch.setattr(
        "corsi.orchestration.engine.edit._finalize_edit",
        _interrupt,
    )

    class _SubprocessEditor:
        execution_mode = "subprocess"
        required_capabilities = ()

    kernel = _make_kernel(
        operators={
            "optimize": {
                "module": _SubprocessEditor.__module__,
                "name": _SubprocessEditor.__qualname__,
            }
        }
    )
    kernel.snapshots = SimpleNamespace(
        load=lambda sid: Snapshot(sid, None, sid, {"src/a.py": FileState(b"x")}),
    )
    req = EditTask(instruction="edit", focus_paths=("src/a.py",))

    gen = run_edit_steps(kernel, "k-int", "s0", _SubprocessEditor(), request=req)
    with pytest.raises(RuntimeError, match="interrupted"):
        next(gen)
    assert cleaned == []


def test_subprocess_edit_forwards_guardrail_globs(tmp_path: Path):
    guard = ScopeGuard(ScopeSpec(("src/**",)), guardrail_globs=("secrets/**", "deploy.sh"))
    snap = Snapshot("s0", None, "s0", {"src/a.py": FileState(b"print(1)\n")})
    kernel = _make_kernel(scope=guard)
    kernel.executor = SimpleNamespace(recover=lambda _eid: None)
    kernel.snapshots = SimpleNamespace(
        load=lambda _sid: snap,
        view=lambda _s, _g: ScopeView("s0", {"src/a.py": b"print(1)\n"}),
    )
    ctx = _build_operator_context(kernel, "k1", role="optimize", slot="optimize", include_capabilities=False)
    prep = _prepare_edit_exec(
        kernel,
        "k1",
        {"module": "m", "name": "C"},
        parent_snap=snap,
        effective_scope=guard,
        workspace_policy={},
        request=EditTask(instruction="edit"),
        ctx=ctx,
        slot="stage.a.optimize",
        timeout_s=10.0,
    )
    try:
        ws = prep.kwargs["workspace"]
        assert ws["guardrail_globs"] == ["secrets/**", "deploy.sh"]
        assert "guardrail_globs" not in ws["scope"]
    finally:
        if prep.tmp_ctx is not None:
            prep.tmp_ctx.cleanup()


def test_scoped_runtime_inherits_and_unions_guardrail_globs():
    parent_guard = ScopeGuard(ScopeSpec(("src/**",)), guardrail_globs=("guard/a/**",))
    kernel = _make_kernel(scope=parent_guard, operators={"optimize": {"module": "m", "name": "C"}})
    base = SimpleNamespace(kernel=kernel, scope_spec=parent_guard.spec, open_streams=set())

    scoped_map = ScopedRuntime(
        base,
        stage_id="a",
        cycle_index=0,
        phase="harness",
        base_attempt=0,
        stage_max_attempts=2,
        scope_spec={"editable_globs": ("src/sub/**",), "guardrail_globs": ("guard/b/**",)},
    )
    assert scoped_map._scope_guard.guardrail_globs == ("guard/a/**", "guard/b/**")

    scoped_omit = ScopedRuntime(
        base,
        stage_id="b",
        cycle_index=0,
        phase="harness",
        base_attempt=0,
        stage_max_attempts=2,
        scope_spec=ScopeSpec(("src/sub/**",)),
    )
    assert scoped_omit._scope_guard.guardrail_globs == ("guard/a/**",)


def test_llm_diagnoser_history_files_uses_sorted_view_files():
    view = SimpleNamespace(files={"z.py": b"1", "a.py": b"2"})
    state = SimpleNamespace(view=lambda _sid: view)
    result = _query_state_history(state, {"kind": "files", "snapshot_id": "s0"})
    assert result == {"kind": "files", "snapshot_id": "s0", "paths": ["a.py", "z.py"]}


def test_run_compute_none_operator_raises_configuration_error():
    kernel = _make_kernel()
    with pytest.raises(OperatorConfigurationError, match="diagnose"):
        run_compute(kernel, "k1", None, request={}, slot="diagnose")


def test_invalid_insight_prevents_slot_state_commit_and_replays():
    assert InvalidInsightError in _DETERMINISTIC_CALL_ERRORS
    assert InvalidInsightError in _BUSINESS_FAILURES

    run_state = _DummyRunState(fail_insight=True)
    kernel = _make_kernel(run_state=run_state)

    class _InsightOp:
        execution_mode = "in_process"
        writes_insights = True
        required_capabilities = ()

        def run(self, _request, _ctx):
            return SimpleNamespace(
                insights=(Insight(kind="note", summary="plain", evidence_ids=("s0",)),),
                next_slot_state={"dirty": True},
            )

    with pytest.raises(InvalidInsightError, match="bad insight"):
        run_compute(kernel, "k-ins", _InsightOp(), request={}, role="readonly", slot="custom")
    assert run_state.slot_states == []
    with pytest.raises(InvalidInsightError, match="bad insight"):
        _replay_terminal_failure(kernel, "k-ins")


@pytest.mark.parametrize(
    ("payload", "expected_exc"),
    [
        ({"failure_kind": "ScopeViolation", "reason": "bad", "paths": ["a.py"]}, ScopeViolation),
        ({"failure_kind": "InvalidOperatorOutput", "reason": "bad out"}, InvalidOperatorOutput),
        ({"failure_kind": "InvalidEvaluationResult", "reason": "bad eval"}, InvalidEvaluationResult),
        ({"failure_kind": "OperatorConfigurationError", "reason": "bad cfg"}, OperatorConfigurationError),
        ({"failure_kind": "InvalidInsightError", "reason": "bad insight"}, InvalidInsightError),
        ({"failure_kind": "TimeoutError", "reason": "slow"}, TimeoutError),
        ({"failure_kind": "StatePermissionError", "reason": "denied"}, StatePermissionError),
        ({"status": "failed", "failure_kind": "SomeUnknownError", "reason": "boom"}, ExecutionFailed),
    ],
)
def test_raise_subprocess_failure_restores_exception_types(payload: dict, expected_exc: type[BaseException]):
    kernel = _make_kernel()
    with pytest.raises(expected_exc):
        _raise_subprocess_failure(
            payload,
            kernel=kernel,
            op_kind="compute",
            slot="diagnose",
            key="k1",
            timeout_s=5.0,
            duration_ms=1.0,
        )


def test_batch_propagates_execution_uncertain_and_catches_business_failures():
    kernel = _make_kernel()

    def _compute(key, op, **_kw):
        return op(key)

    rt = SimpleNamespace(_kernel=kernel, compute=_compute)

    def _uncertain(_k):
        raise ExecutionUncertain("lost worker")

    with pytest.raises(ExecutionUncertain, match="lost worker"):
        run_map_ops(rt, "b1", [OpSpec(key="k1", operator=_uncertain, request={})])

    def _business(_k):
        raise InvalidOperatorOutput("bad")

    rows = run_map_ops(rt, "b2", [OpSpec(key="k2", operator=_business, request={})])
    assert len(rows) == 1 and rows[0].failed and isinstance(rows[0].error, InvalidOperatorOutput)


def test_batch_parallel_threads_do_not_mutate_shared_active_stage():
    kernel = _make_kernel()
    kernel.active_stage = "initial"
    seen_parallel_flags: list[bool] = []
    lock = threading.Lock()

    class _CustomRead:
        execution_mode = "in_process"
        required_capabilities = ()

        def run(self, _req, _ctx):
            with lock:
                seen_parallel_flags.append(in_parallel_batch())
            return {"ok": True}

    rt = SimpleNamespace(
        _kernel=kernel,
        compute=lambda key, op, **kw: run_compute(kernel, key, op, **kw),
    )
    specs = [
        OpSpec(key=f"p{i}", operator=_CustomRead(), request={}, role="readonly", slot="custom")
        for i in range(4)
    ]
    results = run_map_ops(rt, "b-par", specs, max_concurrency=2)
    assert all(not r.failed for r in results)
    assert seen_parallel_flags == [True, True, True, True]
    assert kernel.active_stage == "initial"


def test_build_subprocess_model_config_returns_none_without_fallback():
    called = []

    def _model_fn(key, stage, parent_obj, exec_id, *, role=None, spec_override=None):
        called.append((key, stage, exec_id, role, spec_override))
        return None

    kernel = _make_kernel(
        model={"client": {"module": "m", "name": "C"}},
        model_fn=_model_fn,
    )
    result = _build_subprocess_model_config(
        kernel,
        role="filter",
        key="k1",
        snapshot_id=None,
        spec_override={"module": "m", "name": "F"},
    )
    assert result is None
    assert len(called) == 1


def test_infer_role_filter_list_and_no_prefix_escalation():
    class GatewayChecker:
        pass

    class SelectionHelper:
        pass

    assert infer_role([MagicMock()]) == "filter"
    assert infer_role(GatewayChecker()) == "readonly"
    assert infer_role(SelectionHelper()) == "readonly"


def test_compute_standard_roles_fail_closed_and_readonly_allows_dict():
    kernel = _make_kernel()

    class _BadDiagnose:
        execution_mode = "in_process"
        required_capabilities = ()

        def run(self, _req, _ctx):
            return {"not": "a DiagnosisReport"}

    from corsi.contracts.models import DiagnoseInput, ScopeView

    with pytest.raises(InvalidOperatorOutput, match="DiagnosisReport"):
        run_compute(
            kernel,
            "k-diag",
            _BadDiagnose(),
            request=DiagnoseInput(parent=ScopeView("root", {}), rollout={}),
            role="diagnose",
            slot="diagnose",
        )

    class _CustomReadonly:
        execution_mode = "in_process"
        required_capabilities = ()

        def run(self, _req, _ctx):
            return {"custom": 123}

    assert run_compute(kernel, "k-ro", _CustomReadonly(), request={}, role="readonly", slot="custom") == {
        "custom": 123
    }


def test_filters_raise_invalid_operator_output_instead_of_type_error():
    kernel = _make_kernel()

    class _BadFilter:
        execution_mode = "in_process"
        required_capabilities = ()

        def run(self, _req, _ctx):
            return "not-a-decision"

    with pytest.raises(InvalidOperatorOutput):
        _run_filter_sequence(kernel, "f1", [_BadFilter()], request={})

    kernel.journal.put("f2:0", {"value": "bad-cached"})
    with pytest.raises(InvalidOperatorOutput):
        _run_filter_sequence(kernel, "f2", [_BadFilter()], request={})


def test_agent_tree_selector_subprocess_and_agent_gate_conditions_id():
    assert AgentTreeSelector.execution_mode == "subprocess"

    gate = AgentGate()
    parent = {
        "split": "val",
        "complete": True,
        "conditions": {"conditions_id": "cond-a"},
        "metrics": {"correct": 0.5, "tokens": 10},
        "items": [{"task_id": "t1", "repetition": 0, "scores": {"correct": 1}}],
    }
    child = {
        "split": "val",
        "complete": True,
        "conditions": {"conditions_id": "cond-b"},
        "metrics": {"correct": 1.0, "tokens": 10},
        "items": [{"task_id": "t1", "repetition": 0, "scores": {"correct": 1}}],
    }
    with pytest.raises(InvalidEvaluationResult, match="conditions_id"):
        gate.decide(child, parent, None)


def test_build_operator_context_enforces_required_capabilities():
    kernel = _make_kernel()
    kernel.llm_client = object()
    kernel.model_catalog = object()
    kernel.trainer_client = object()

    class _NoCapFilter:
        required_capabilities = ()

    ctx_filter = _build_operator_context(
        kernel, "c1", role="filter", slot="filter", operator=_NoCapFilter()
    )
    assert ctx_filter.llm is None
    assert ctx_filter.trainer is None
    assert ctx_filter.model_catalog is None

    class _LegacyDiagnose:
        required_capabilities = ()

    ctx_diag = _build_operator_context(
        kernel, "c2", role="diagnose", slot="diagnose", operator=_LegacyDiagnose()
    )
    assert ctx_diag.llm is kernel.llm_client
    assert ctx_diag.model_catalog is kernel.model_catalog
    assert ctx_diag.trainer is None

    class _TrainerOnly:
        required_capabilities = ("trainer",)

    ctx_tr = _build_operator_context(
        kernel, "c3", role="optimize", slot="optimize", operator=_TrainerOnly()
    )
    assert ctx_tr.llm is None
    assert ctx_tr.trainer is kernel.trainer_client
    assert ctx_tr.model_catalog is kernel.model_catalog

    # Ensure DiagnosisReport import is exercised cleanly in standard role path
    class _GoodDiagnose:
        execution_mode = "in_process"
        required_capabilities = ()

        def run(self, _req, _ctx):
            return DiagnosisReport("s0", "ok")

    assert run_compute(kernel, "k-ok-diag", _GoodDiagnose(), request={}, role="diagnose").summary == "ok"
