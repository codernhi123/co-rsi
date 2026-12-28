# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""PR3 verification: kernel WorkStream, deleted legacy modules, cross-algorithm pairing, and RunState wiring."""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest

from corsi.algorithm.arbor.operators.diagnose.arbor_distiller import ArborDistiller
from corsi.algorithm.darwinx.operators.diagnose.darwinx_merge_planner import DarwinXMergePlanner
from corsi.algorithm.darwinx.operators.select.darwinx_complementary_selector import DarwinXComplementarySelector
from corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_module_router import ModularRSIModuleRouter
from corsi.contracts.models import (
    DecisionSummary,
    EditTask,
    FileState,
    Insight,
    SelectInput,
)
from corsi.kernel.recipe import normalize_recipe
from corsi.kernel.scheduling.stream import WorkStream
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.storage.snapshot_store import build_snapshot
from tests.unit_tests.kernel.runtime_scenarios import make_kernel
from tests.unit_tests.orchestration.test_six_stage_create_run_e2e import make_config

pytestmark = pytest.mark.unit


class StreamReadOp:
    permission = "readonly"
    execution_mode = "in_process"

    @staticmethod
    def run(request, ctx):
        del ctx
        return f"read:{getattr(request, 'step', request)}"


class StreamEditOp:
    permission = "workspace_write"
    execution_mode = "in_process"

    @staticmethod
    def edit(workspace, request, ctx):
        del ctx
        current = workspace.read_bytes("main.py")
        workspace.write_bytes("main.py", current + f"# {request.instruction}\n".encode())


def test_work_stream_is_business_stateless_and_lives_in_kernel(tmp_path: Path):
    sched_dir = Path("corsi/kernel/scheduling")
    for py_file in sched_dir.rglob("*.py"):
        tree = ast.parse(py_file.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("corsi.orchestration"), py_file
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("corsi.orchestration"), py_file

    kernel, root = make_kernel(tmp_path / "stream")
    kernel.operators["select"] = {"module": __name__, "name": "StreamReadOp", "config": {}}
    kernel.operators["optimize"] = {"module": __name__, "name": "StreamEditOp", "config": {}}
    rt = OrchestrationRuntime(kernel)
    initial = [
        {"key": "read-1", "kind": "compute", "slot": "select", "request": SelectInput()},
        {"key": "edit-1", "kind": "edit", "parent_id": root.snapshot_id, "task": EditTask(instruction="v1")},
        {"key": "eval-1", "kind": "evaluate", "snapshot_id": root.snapshot_id, "split": "train"},
    ]
    stream = rt.work_stream("pr3-stream", initial, window_size=2, max_staleness=1)
    assert isinstance(stream, WorkStream)
    assert not hasattr(stream, "state")
    assert stream.window_size == 2
    assert stream.max_staleness == 1
    assert len(stream.pending) == 2
    assert len(stream.queued) == 1

    seen = {}
    while stream.pending:
        batch = stream.wait_completed()
        assert batch
        for item in batch:
            seen[item.key] = item.value
        stream.commit(successors=())
    assert set(seen) == {"read-1", "edit-1", "eval-1"}
    assert seen["edit-1"][0].snapshot_id != root.snapshot_id
    assert seen["eval-1"]["complete"] is True


@pytest.mark.parametrize("module_name", ["corsi.orchestration.search_stream", "corsi.kernel.evaluation.probe"])
def test_deprecated_search_stream_and_probe_modules_are_deleted(module_name):
    with pytest.raises(ImportError):
        importlib.import_module(module_name)


def test_cross_algorithm_raw_passthrough_and_opro_text_normalize(tmp_path: Path):
    cfg = make_config(tmp_path)
    cfg["orchestrator"]["operators"]["diagnose"] = {"use": "raw_passthrough"}
    cfg["orchestrator"]["operators"]["optimize"] = {
        "use": "opro_text",
        "config": {"objective": "improve score without plan lock"},
    }
    resolved = normalize_recipe(cfg, base_dir=tmp_path)
    assert resolved.config["orchestrator"]["operators"]["diagnose"]["name"] == "RawPassthrough"
    assert resolved.config["orchestrator"]["operators"]["optimize"]["name"] == "OPROTextOptimizer"


def test_standalone_role_operators_populate_and_read_live_run_state(tmp_path: Path):
    kernel, root = make_kernel(tmp_path / "roles")
    rt = OrchestrationRuntime(kernel)
    rt.state.register_root(root.snapshot_id)
    # Create two candidate snapshots with complementary Train scores.
    snap_a = kernel.snapshots.save(build_snapshot({"main.py": FileState(b"pass  # a\n")}, parent=root))
    snap_b = kernel.snapshots.save(build_snapshot({"main.py": FileState(b"pass  # b\n")}, parent=root))
    rt.state.record_scratch("cand-a", snap_a.snapshot_id, base_snapshot_id=root.snapshot_id, origin_parent_id=root.snapshot_id, step_key="cand-a", intent="try a")
    rt.state.attach_rollout_scores("eval-a", snap_a.snapshot_id, train_metrics={"score": 0.5}, train_task_scores={"t1": 1.0, "t2": 0.0})
    rt.retain("retain-a", snap_a.snapshot_id, parents=(root.snapshot_id,), kind="promoted")

    rt.state.record_scratch("cand-b", snap_b.snapshot_id, base_snapshot_id=root.snapshot_id, origin_parent_id=root.snapshot_id, step_key="cand-b", intent="try b")
    rt.state.attach_rollout_scores("eval-b", snap_b.snapshot_id, train_metrics={"score": 0.5}, train_task_scores={"t1": 0.0, "t2": 1.0})
    rt.retain("retain-b", snap_b.snapshot_id, parents=(root.snapshot_id,), kind="promoted")

    # ArborDistiller commits a 4-lock Insight into RunState.
    insights = rt.compute(
        "distill-1",
        ArborDistiller(),
        request={
            "parent_id": root.snapshot_id,
            "evidence_ids": (snap_a.snapshot_id,),
            "factual_result": "Avoid empty branch in main.py",
            "kind": "pitfall",
            "use_llm": False,
        },
        slot="distill",
        role="distill",
        target_snapshot_id=snap_a.snapshot_id,
    )
    assert isinstance(insights, tuple) and len(insights) == 1 and isinstance(insights[0], Insight)
    assert any("Avoid empty branch" in row.summary for row in kernel.run_state.insights())

    # DarwinXComplementarySelector & DarwinXMergePlanner operate against live RunState.
    pair_sel = rt.compute(
        "select-pair",
        DarwinXComplementarySelector(),
        request=SelectInput(step=1, allow_pair=True),
        slot="select",
        role="select",
    )
    assert hasattr(pair_sel, "parent_ids") or hasattr(pair_sel, "parent_id")

    merge_task = rt.compute(
        "merge-plan",
        DarwinXMergePlanner(),
        request={"parent_ids": (snap_a.snapshot_id, snap_b.snapshot_id), "use_llm": False},
        slot="merge_plan",
        role="merge_plan",
    )
    assert isinstance(merge_task, EditTask) and "main.py" in merge_task.instruction

    # ModularRSIModuleRouter ranks paths using live RunState failed scratch records.
    kernel.run_state.attach_filter_decision(
        "flt-a",
        snap_a.snapshot_id,
        DecisionSummary(slot="filter", accepted=False, action="reject", reason="bad"),
    )
    routed = rt.compute(
        "route-1",
        ModularRSIModuleRouter(max_paths=2, allowed_globs=("*.py",)),
        request={"parent_view": rt.view(root.snapshot_id), "allowed_globs": ("*.py",)},
        slot="route",
        role="route",
    )
    assert routed == ("main.py",)


def test_work_stream_sqlite_ledger_persists_large_bytes_successor_payload(tmp_path: Path):
    from corsi.kernel.dispatch.worker import decode, encode
    from corsi.substrate.leasing.sqlite_ledger import SqliteLedger

    ledger_path = tmp_path / "ledger.sqlite"
    payload_bytes = (b"binary-successor-chunk-" * 256) + b"\x00\xff\xfe"
    assert len(payload_bytes) >= 4096

    ledger = SqliteLedger(ledger_path)
    try:
        ledger.append_decision(
            "stream-bytes",
            0,
            consumed=("init-0",),
            cancelled=(),
            successors={"$wire_buffers": encode({"blob": payload_bytes})},
            state={"cursor": 1},
            champion_generation=0,
        )
    finally:
        ledger.close()

    reopened = SqliteLedger(ledger_path)
    try:
        rows = reopened.load_decisions("stream-bytes")
        assert len(rows) == 1
        successors = rows[0]["successors"]
        assert isinstance(successors, dict) and "$wire_buffers" in successors
        decoded = decode(successors["$wire_buffers"])
        assert decoded == {"blob": payload_bytes}
    finally:
        reopened.close()
