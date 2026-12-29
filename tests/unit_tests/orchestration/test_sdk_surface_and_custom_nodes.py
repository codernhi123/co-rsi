# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests locking the public SDK surface, RuntimePort alignment, and custom ReadOperator recovery."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import time
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any

import pytest

import corsi.orchestration.sdk as sdk
from corsi.contracts.benchmark import Task
from corsi.contracts.interfaces import ReadOperator
from corsi.contracts.models import FileState, OperatorContext, ScopeSpec
from corsi.contracts.recipe import ConfigurationError
from corsi.kernel.dispatch.worker import ExecutionFailed, ExecutionUncertain, RecoverableExecutionError
from corsi.kernel.runtime import Kernel
from corsi.orchestration.context import RuntimePort
from corsi.orchestration.engine.scoped import ScopedRuntime
from corsi.orchestration.engine.subprocess_common import (
    _collect_execution_receipt,
    _execution_id,
    _load_latest_receipt,
)
from corsi.orchestration.engine.subprocess_read import execute_read_subprocess_steps
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.configuration import stage_overrides
from corsi.substrate.leasing.probe_spi import ResourceRequest
from corsi.substrate.metering.llm_meter import BudgetExhausted
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.benchmark import evaluation_prepared
from tests.unit_tests.kernel.runtime_scenarios import Benchmark, make_kernel, spec

pytestmark = pytest.mark.unit

EXPECTED_SDK_ALL = frozenset(
    {
        "AttemptStatus",
        "AttemptSummary",
        "BudgetExhausted",
        "BudgetSnapshot",
        "CallResult",
        "CandidateRecord",
        "CandidateWorkspace",
        "ConfigurationError",
        "Decision",
        "DiagnoseInput",
        "DiagnosisReport",
        "DiagnosticFinding",
        "EditOperator",
        "EditReceipt",
        "EditTask",
        "EvalReport",
        "ExecutionFailed",
        "FileChange",
        "FilterInput",
        "GateInput",
        "Insight",
        "OpSpec",
        "OperatorContext",
        "OrchestrationContext",
        "OrchestratorRef",
        "ParentSelection",
        "ReadOperator",
        "ResourceRequest",
        "RolloutBatch",
        "RolloutInput",
        "RolloutPlan",
        "RuntimePort",
        "ScopeSpec",
        "ScopeView",
        "SelectInput",
        "Stage",
        "StateView",
        "UnifiedDiff",
        "ValScore",
        "fields",
        "integer",
        "number",
        "runtime_max_attempts",
        "runtime_seed",
        "text",
    }
)

FORBIDDEN_INTERNAL_EXPORTS = (
    "ExecutionUncertain",
    "Journal",
    "Coordinator",
    "RunQuotaScope",
    "LogicalMutexPool",
    "ProcessExecutor",
    "WorkerReceiptWriter",
    "OrchestrationRuntime",
    "ScopedRuntime",
    "Kernel",
    "Archive",
    "SnapshotStore",
    "ScopeGuard",
    "UsageMeter",
    "RecoverableExecutionError",
)

EXPECTED_RUNTIME_PROPERTIES = (
    "run_id",
    "max_attempts",
    "run_seed",
    "state",
    "budget",
    "scope_spec",
)

EXPECTED_RUNTIME_METHODS = (
    "compute",
    "submit_compute",
    "edit",
    "submit_edit",
    "rollout",
    "evaluate",
    "retain",
    "map_ops",
    "wait_any",
    "cancel",
    "load_state",
    "save_state",
    "finish",
    "finish_selected",
)

FORBIDDEN_RUNTIME_PORT_CEREMONY = (
    "start",
    "terminal",
    "started",
    "register_parent",
    "begin_round",
    "rounds",
    "finish_attempt",
    "conclude_gate",
    "record_candidate",
    "record_result",
    "inherit",
    "fail",
)


@dataclass
class _CounterFile:
    path: str

    def bump(self) -> int:
        target = Path(self.path)
        count = 0
        if target.exists():
            count = int(target.read_text(encoding="utf-8").strip() or "0")
        count += 1
        target.write_text(str(count), encoding="utf-8")
        return count


class _CustomNodeOp:
    """In-process custom ReadOperator for slot dispatch and stage_overrides tests."""

    permission = "readonly"
    execution_mode = "in_process"
    required_capabilities: tuple[str, ...] = ()

    def __init__(self, slot_name: str) -> None:
        self.slot_name = slot_name

    def run(self, request: Any, ctx: OperatorContext) -> dict[str, Any]:
        return {
            "slot": self.slot_name,
            "call_id": ctx.call_id,
            "payload": request,
        }


class _InProcessMultiReceiptOp:
    """In-process ReadOperator saving multiple receipts and inspecting last_receipt."""

    permission = "readonly"
    execution_mode = "in_process"
    required_capabilities: tuple[str, ...] = ()
    supports_receipt_recovery = True

    def __init__(self, fail_first: bool = False) -> None:
        self.fail_first = fail_first
        self.calls = 0

    def run(self, request: Any, ctx: OperatorContext) -> dict[str, Any]:
        del request
        self.calls += 1
        seen_before = dict(ctx.last_receipt) if isinstance(ctx.last_receipt, dict) else ctx.last_receipt
        assert callable(ctx.save_receipt), "Expected ctx.save_receipt callback"
        ctx.save_receipt({"step": 1, "completed": ["job-1"]})
        ctx.save_receipt({"step": 2, "completed": ["job-1", "job-2"]})
        if self.fail_first and self.calls == 1:
            raise RecoverableExecutionError("simulated transient failure after receipt")
        return {"calls": self.calls, "seen_before": seen_before}


class _InvalidResourceOp:
    """In-process ReadOperator declaring a non-ResourceRequest class attribute."""

    permission = "readonly"
    execution_mode = "in_process"
    required_capabilities: tuple[str, ...] = ()
    resource_request = "timing_mutex"

    @staticmethod
    def run(request: Any, ctx: OperatorContext) -> dict[str, Any]:
        del request, ctx
        return {"ok": True}


class SubprocessReceiptRecoveryOp:
    """Subprocess ReadOperator that writes receipt.json then crashes once with os._exit(137)."""

    permission = "readonly"
    execution_mode = "subprocess"
    required_capabilities: tuple[str, ...] = ()
    supports_receipt_recovery = True

    def __init__(self, counter_path: str) -> None:
        self.counter_path = counter_path

    def run(self, request: Any, ctx: OperatorContext) -> dict[str, Any]:
        del request
        attempt = _CounterFile(self.counter_path).bump()
        seen_before = dict(ctx.last_receipt) if isinstance(ctx.last_receipt, dict) else ctx.last_receipt
        if attempt == 1:
            assert callable(ctx.save_receipt), "Expected ctx.save_receipt in subprocess worker"
            ctx.save_receipt({"completed_jobs": ["job-1", "job-2"], "partial": True})
            os._exit(137)
        completed = list((seen_before or {}).get("completed_jobs") or ())
        completed.extend(["job-3", "job-4"])
        if callable(ctx.save_receipt):
            ctx.save_receipt({"completed_jobs": completed, "partial": False})
        return {"attempt": attempt, "seen_before": seen_before, "completed_jobs": completed}


class _CancelledError(RuntimeError):
    cancelled = True


class SubprocessNonRetryableReceiptOp:
    """Subprocess ReadOperator that writes receipt.json then fails with a non-retryable terminal state."""

    permission = "readonly"
    execution_mode = "subprocess"
    required_capabilities: tuple[str, ...] = ()
    supports_receipt_recovery = True

    def __init__(self, counter_path: str, mode: str) -> None:
        self.counter_path = counter_path
        self.mode = mode

    def run(self, request: Any, ctx: OperatorContext) -> dict[str, Any]:
        del request
        _CounterFile(self.counter_path).bump()
        if callable(ctx.save_receipt):
            ctx.save_receipt({"completed_jobs": ["job-1"], "mode": self.mode})
        if self.mode == "budget_exhausted":
            raise BudgetExhausted("budget_exhausted")
        if self.mode == "cancelled":
            raise _CancelledError("cancelled")
        raise ValueError(f"Unknown mode: {self.mode}")


def _read_counter(path: Path) -> int:
    if not path.exists():
        return 0
    return int(path.read_text(encoding="utf-8").strip() or "0")


def test_sdk_all_exact_surface_and_no_internal_leaks() -> None:
    """Lock sdk.__all__ to the exact frozen symbol set and block internal leaks."""
    exported = set(sdk.__all__)
    public_dir = {name for name in dir(sdk) if not name.startswith("_")}

    assert len(sdk.__all__) == len(exported), "sdk.__all__ must not contain duplicate names"
    assert exported == EXPECTED_SDK_ALL
    assert public_dir == EXPECTED_SDK_ALL
    assert {"CallResult", "ResourceRequest", "RuntimePort"} <= exported
    assert sdk.ResourceRequest is ResourceRequest

    for symbol in FORBIDDEN_INTERNAL_EXPORTS:
        assert symbol not in exported, f"Internal symbol leaked in sdk.__all__: {symbol}"
        assert symbol not in public_dir, f"Internal symbol leaked in dir(sdk): {symbol}"

    for name in sdk.__all__:
        assert hasattr(sdk, name), f"Missing exported symbol on sdk module: {name}"


def test_runtime_port_matches_orchestration_runtime_without_legacy_attempt_methods() -> None:
    """RuntimePort aligns with OrchestrationRuntime and excludes legacy attempt ceremony."""
    for prop_name in EXPECTED_RUNTIME_PROPERTIES:
        assert hasattr(RuntimePort, prop_name), f"RuntimePort missing property: {prop_name}"
        assert isinstance(getattr(RuntimePort, prop_name), property)
        assert hasattr(OrchestrationRuntime, prop_name), f"OrchestrationRuntime missing property: {prop_name}"

    for method_name in EXPECTED_RUNTIME_METHODS:
        assert callable(getattr(RuntimePort, method_name, None)), f"RuntimePort missing method: {method_name}"
        assert callable(
            getattr(OrchestrationRuntime, method_name, None)
        ), f"OrchestrationRuntime missing method: {method_name}"

    for forbidden in FORBIDDEN_RUNTIME_PORT_CEREMONY:
        assert not hasattr(RuntimePort, forbidden), f"Legacy method leaked into RuntimePort: {forbidden}"

    assert hasattr(ReadOperator, "supports_receipt_recovery")
    assert ReadOperator.supports_receipt_recovery is False
    assert hasattr(ReadOperator, "resource_request")
    assert ReadOperator.resource_request is None

    ctx_fields = {f.name for f in fields(OperatorContext)}
    assert "last_receipt" in ctx_fields
    assert "save_receipt" in ctx_fields
    empty_ctx = OperatorContext(call_id="ctx-check")
    assert empty_ctx.last_receipt is None
    assert empty_ctx.save_receipt is None


@pytest.mark.parametrize("method_name", ("compute", "submit_compute"))
def test_runtime_compute_and_submit_compute_accept_resource_request_kwarg(method_name: str) -> None:
    """OrchestrationRuntime compute/submit_compute match RuntimePort's resource_request parameter."""
    port_sig = inspect.signature(getattr(RuntimePort, method_name))
    rt_sig = inspect.signature(getattr(OrchestrationRuntime, method_name))
    assert "resource_request" in port_sig.parameters
    assert "resource_request" in rt_sig.parameters, (
        f"OrchestrationRuntime.{method_name} missing resource_request keyword parameter"
    )


def test_custom_read_operator_slots_and_stage_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom ReadOperator slots dispatch via compute/submit_compute and honor stage_overrides."""
    custom_slots = ("compile", "simulate", "measure", "profile")
    raw_overrides = {
        "compile": {"timeout": 12},
        "simulate": {"timeout": 15},
        "measure": {"timeout": 20},
        "profile": {"timeout": 25},
    }
    normalized = stage_overrides(raw_overrides, 60, extra_stages=custom_slots)
    assert normalized == raw_overrides

    with pytest.raises(ConfigurationError, match="Unknown stage"):
        stage_overrides({"undeclared": {"timeout": 10}}, 60, extra_stages=custom_slots)

    with pytest.raises(ConfigurationError, match="Unknown stage"):
        make_kernel(tmp_path / "bad", stage_overrides=raw_overrides)

    orch_file = tmp_path / "custom_slots_orch.py"
    orch_file.write_text(
        "class Orchestrator:\n"
        "    configurable_operators = ('compile', 'simulate', 'measure', 'profile')\n"
        "    fixed_operators = {}\n"
        "    required_training_splits = frozenset()\n"
        "    normal_endings = ('done',)\n"
        "    @staticmethod\n"
        "    def normalize_config(raw_config=None):\n"
        "        return dict(raw_config or {})\n"
        "    def run(self, ctx):\n"
        "        return ctx.runtime.finish('done', [])\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))

    run_root = tmp_path / "custom"
    store = SnapshotStore(run_root, FileRules(lambda _: True, "all"))
    root = store.save(build_snapshot({"main.py": FileState(b"pass\n")}))
    archive = Archive(run_root / "run", "run", snapshots={"run": store})
    tasks = tuple(Task(split, split, split, {"input": split}) for split in ("train", "val", "test"))
    operators = {slot: spec("Operators", run_root / "ops.log", mode="normal") for slot in custom_slots}
    kernel = Kernel(
        archive,
        store,
        operators,
        spec("Target", run_root / "eval.log"),
        dict(
            spec("Benchmark", run_root / "eval.log"),
            prepared=evaluation_prepared(Benchmark, tasks),
            runtime=dict(directory=str(archive.directory), run_id="run", root_id=root.snapshot_id),
        ),
        tasks,
        scope=ScopeSpec(("main.py",)),
        implementation_id="test-v1",
        orchestrator={"module": "custom_slots_orch", "name": "Orchestrator"},
        stage_overrides=raw_overrides,
    )
    try:
        rt = OrchestrationRuntime(kernel)
        for slot in custom_slots:
            expected_timeout = float(raw_overrides.get(slot, {}).get("timeout", 0))
            assert kernel.hooks.resolve_timeout("compute", slot) == expected_timeout

            sync_res = rt.compute(f"sync:{slot}", _CustomNodeOp(slot), request={"step": 1}, slot=slot)
            assert sync_res == {"slot": slot, "call_id": f"sync:{slot}", "payload": {"step": 1}}

            handle = rt.submit_compute(f"async:{slot}", _CustomNodeOp(slot), request={"step": 2}, slot=slot)
            done = rt.wait_any((handle,))
            call_result = done.result()
            assert not call_result.failed
            assert call_result.value == {"slot": slot, "call_id": f"async:{slot}", "payload": {"step": 2}}

            term = kernel.journal.get(f"call:sync:{slot}:terminal")
            assert isinstance(term, dict)
            assert term.get("status") == "completed"
    finally:
        kernel.close()


def test_in_process_save_receipt_multiple_calls_and_last_receipt_visibility(tmp_path: Path) -> None:
    """In-process save_receipt allows repeated updates and exposes last_receipt on recovery."""
    kernel, _root = make_kernel(tmp_path, max_retries=1)
    try:
        rt = OrchestrationRuntime(kernel)
        ok_op = _InProcessMultiReceiptOp(fail_first=False)
        res = rt.compute("inproc:ok", ok_op, request={"x": 1}, slot="measure")
        assert res.get("calls") == 1
        assert res.get("seen_before") is None

        recover_op = _InProcessMultiReceiptOp(fail_first=True)
        with pytest.raises(RecoverableExecutionError):
            rt.compute("inproc:recover", recover_op, request={"x": 2}, slot="measure")
        res_recover = rt.compute("inproc:recover", recover_op, request={"x": 2}, slot="measure")
        assert res_recover.get("calls") == 2
        assert res_recover.get("seen_before") == {"step": 2, "completed": ["job-1", "job-2"]}
    finally:
        kernel.close()


def test_subprocess_receipt_recovery_runs_with_max_retries_zero(tmp_path: Path) -> None:
    """Subprocess ReadOperator with supports_receipt_recovery recovers when max_retries == 0."""
    counter = tmp_path / "recovery.count"
    kernel, _root = make_kernel(tmp_path, max_retries=0)
    try:
        rt = OrchestrationRuntime(kernel)
        op_spec = {
            "module": __name__,
            "name": "SubprocessReceiptRecoveryOp",
            "config": {"counter_path": str(counter)},
        }
        result = rt.compute("sub:recover", op_spec, request={"job_count": 4}, slot="measure")
        assert _read_counter(counter) == 2
        assert result.get("attempt") == 2
        assert result.get("seen_before") == {"completed_jobs": ["job-1", "job-2"], "partial": True}
        assert result.get("completed_jobs") == ["job-1", "job-2", "job-3", "job-4"]
    finally:
        kernel.close()


def test_subprocess_execution_uncertain_fails_closed_even_with_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ExecutionUncertain must propagate without retrying even when receipt.json exists."""
    import hashlib

    kernel, _root = make_kernel(tmp_path, max_retries=0)
    try:
        key = "sub:uncertain"
        exec_id = f"{_execution_id(kernel, 'compute', key)}:0"
        exec_dir = kernel.executor.directory / hashlib.sha256(exec_id.encode()).hexdigest()
        exec_dir.mkdir(parents=True, exist_ok=True)
        (exec_dir / "receipt.json").write_text(json.dumps({"completed_jobs": ["job-1"]}), encoding="utf-8")

        def _always_uncertain(_exec_id: str) -> None:
            raise ExecutionUncertain("Previous execution still owns its lock")

        monkeypatch.setattr(kernel.executor, "recover", _always_uncertain)
        op_spec = {
            "module": __name__,
            "name": "SubprocessReceiptRecoveryOp",
            "config": {"counter_path": str(tmp_path / "unused.count")},
        }
        steps = execute_read_subprocess_steps(
            kernel,
            key,
            op_spec,
            method="run",
            request={},
            ctx=OperatorContext(call_id=key),
            role="measure",
            slot="measure",
            timeout_s=30.0,
        )
        with pytest.raises(ExecutionUncertain, match="owns its lock"):
            next(steps)
    finally:
        kernel.close()


@pytest.mark.parametrize("mode", ["budget_exhausted", "cancelled"])
def test_receipt_recovery_skipped_on_non_retryable_terminal(tmp_path: Path, mode: str) -> None:
    """budget_exhausted and cancelled terminal states never retry even when receipt.json exists."""
    counter = tmp_path / f"non_retry_{mode}.count"
    kernel, _root = make_kernel(tmp_path, max_retries=0)
    try:
        rt = OrchestrationRuntime(kernel)
        op_spec = {
            "module": __name__,
            "name": "SubprocessNonRetryableReceiptOp",
            "config": {"counter_path": str(counter), "mode": mode},
        }
        with pytest.raises(BudgetExhausted, match=mode):
            rt.compute(f"sub:terminal:{mode}", op_spec, request={"mode": mode}, slot="measure")
        assert _read_counter(counter) == 1
        receipt_files = list((tmp_path / "run").rglob("receipt.json"))
        assert receipt_files, f"Expected receipt.json to be written before terminal failure ({mode})"
        loaded = json.loads(receipt_files[0].read_text(encoding="utf-8"))
        assert loaded.get("mode") == mode
    finally:
        kernel.close()


@pytest.mark.parametrize("bad_req", ["gpu", {"domain": "gpu"}, 123])
def test_invalid_resource_request_type_raises_type_error(tmp_path: Path, bad_req: Any) -> None:
    """Non-ResourceRequest values passed to compute/submit_compute or ScopedRuntime raise TypeError."""
    kernel, _root = make_kernel(tmp_path)
    try:
        rt = OrchestrationRuntime(kernel)
        scoped = ScopedRuntime(
            rt,
            stage_id="phase2",
            cycle_index=0,
            phase="main",
            base_attempt=0,
            stage_max_attempts=1,
        )
        with pytest.raises(TypeError):
            rt.compute(
                "bad:sync",
                _CustomNodeOp("measure"),
                request={"k": 1},
                slot="measure",
                resource_request=bad_req,
            )
        with pytest.raises(TypeError):
            rt.submit_compute(
                "bad:async",
                _CustomNodeOp("measure"),
                request={"k": 2},
                slot="measure",
                resource_request=bad_req,
            )
        with pytest.raises(TypeError):
            scoped.compute(
                "bad:scoped_sync",
                _CustomNodeOp("measure"),
                request={"k": 1},
                slot="measure",
                resource_request=bad_req,
            )
        with pytest.raises(TypeError):
            scoped.submit_compute(
                "bad:scoped_async",
                _CustomNodeOp("measure"),
                request={"k": 2},
                slot="measure",
                resource_request=bad_req,
            )
        with pytest.raises(TypeError):
            rt.compute("bad:cls", _InvalidResourceOp(), request={"k": 3}, slot="measure")
    finally:
        kernel.close()


class SubprocessRetryableNoReceiptOp:
    """Subprocess ReadOperator opting into receipt recovery and retry_safe without writing a receipt."""

    permission = "readonly"
    execution_mode = "subprocess"
    required_capabilities: tuple[str, ...] = ()
    supports_receipt_recovery = True
    retry_safe = True

    @staticmethod
    def run(request: Any, ctx: OperatorContext) -> dict[str, Any]:
        del request, ctx
        return {"ok": True}


def test_receipt_recovery_does_not_inflate_regular_retry_budget_without_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With max_retries=0 and no receipt, supports_receipt_recovery must not grant a regular retry."""
    kernel, _root = make_kernel(tmp_path, max_retries=0)
    try:
        op_spec = {"module": __name__, "name": "SubprocessRetryableNoReceiptOp", "config": {}}

        # Case A: retryable failure with no receipt.json runs exactly once.
        steps_a = execute_read_subprocess_steps(
            kernel,
            "sub:no_receipt_retryable",
            op_spec,
            method="run",
            request={},
            ctx=OperatorContext(call_id="sub:no_receipt_retryable"),
            role="measure",
            slot="measure",
            timeout_s=30.0,
        )
        req_a = next(steps_a)
        with pytest.raises(ExecutionFailed, match="transient failure"):
            steps_a.send(
                {
                    "execution_id": req_a.args[0],
                    "status": "failed",
                    "reason": "transient failure",
                    "retryable": True,
                }
            )

        # Case B: unconfirmed launch without ledger proof must not spawn a second ordinal under max_retries=0.
        key_b = "sub:no_receipt_unconfirmed"
        exec_id_b = f"{_execution_id(kernel, 'compute', key_b)}:0"
        kernel.journal.put(f"{key_b}:start:0", {"execution_id": exec_id_b, "started_at": time.time()})
        monkeypatch.setattr(kernel.executor, "recover", lambda _eid: None)

        steps_b = execute_read_subprocess_steps(
            kernel,
            key_b,
            op_spec,
            method="run",
            request={},
            ctx=OperatorContext(call_id=key_b),
            role="measure",
            slot="measure",
            timeout_s=30.0,
        )
        with pytest.raises(ExecutionFailed, match="Launch was not confirmed"):
            next(steps_b)
    finally:
        kernel.close()


def test_receipt_collection_and_loading_prefer_newer_disk_over_stale_journal(tmp_path: Path) -> None:
    """Newer disk receipt and archive mirror must supersede a stale write-once journal entry."""
    kernel, _root = make_kernel(tmp_path, max_retries=0)
    try:
        key = "sub:two_crashes"
        exec_id = f"{_execution_id(kernel, 'compute', key)}:0"
        exec_dir = kernel.executor.directory / hashlib.sha256(exec_id.encode()).hexdigest()
        exec_dir.mkdir(parents=True, exist_ok=True)
        receipt_path = exec_dir / "receipt.json"

        receipt_1 = {"completed_jobs": ["job-1", "job-2"]}
        receipt_2 = {"completed_jobs": ["job-1", "job-2", "job-3", "job-4"]}

        receipt_path.write_text(json.dumps(receipt_1), encoding="utf-8")
        assert _collect_execution_receipt(kernel, key, 0, exec_id) == receipt_1
        assert kernel.journal.get(f"{key}:receipt:0") == receipt_1

        # Simulate Session B overwriting receipt.json then hard-crashing before journal collection.
        receipt_path.write_text(json.dumps(receipt_2), encoding="utf-8")
        assert _load_latest_receipt(kernel, key, 0, execution_id=exec_id) == receipt_2

        # Re-collecting must return R2 and update the archive mirror without conflicting with write-once journal.
        assert _collect_execution_receipt(kernel, key, 0, exec_id) == receipt_2
        assert kernel.journal.get(f"{key}:receipt:0") == receipt_1

        # Even if execution directory receipt is later removed, archive mirror beats stale journal R1.
        receipt_path.unlink()
        assert _load_latest_receipt(kernel, key, 0, execution_id=exec_id) == receipt_2
    finally:
        kernel.close()
