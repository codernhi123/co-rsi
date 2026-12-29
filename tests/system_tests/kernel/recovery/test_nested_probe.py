# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Orthogonal minibatch screening recovery and metering without legacy ProbeService."""

import pytest

from corsi.contracts.models import EditTask, FilterInput
from corsi.orchestration.operator.filter.novelty_and_minibatch_guard import NoveltyAndMinibatchGuard
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.metering.llm_meter import BudgetExhausted
from tests.unit_tests.kernel.runtime_scenarios import make_kernel

pytestmark = pytest.mark.replay_e2e


class _StaticEditor:
    execution_mode = "in_process"

    @staticmethod
    def edit(workspace, task, ctx):
        del task, ctx
        current = workspace.read_bytes("main.py")
        workspace.write_bytes("main.py", current + b"# improved\n")


def test_orthogonal_minibatch_screening_reuses_train_eval_and_meters_usage(tmp_path):
    kernel, root = make_kernel(tmp_path, token_limit=100)
    rt = OrchestrationRuntime(kernel)
    parent_batch = rt.rollout("s0:parent-train", root.snapshot_id)
    new_snap, _receipt = rt.edit(
        "s0:edit",
        root.snapshot_id,
        _StaticEditor(),
        request=EditTask(instruction="improve"),
        origin_parent_id=root.snapshot_id,
    )
    cand_batch = rt.rollout("s0:cand-train", new_snap.snapshot_id)
    assert cand_batch.snapshot_ids == (new_snap.snapshot_id,)
    guard = NoveltyAndMinibatchGuard(1.0, 1, 0.0, True)
    decision = rt.compute(
        "s0:filter",
        guard,
        request=FilterInput(
            parent=rt.view(root.snapshot_id),
            candidate=rt.view(new_snap.snapshot_id),
            diff=rt.state.diff(new_snap.snapshot_id, against=root.snapshot_id),
            rollout=parent_batch,
        ),
        target_snapshot_id=new_snap.snapshot_id,
        slot="filter",
        role="filter",
    )
    assert decision.accepted
    assert kernel.meter.summary(purpose="target_usage")["known_tokens"] == 10
    assert kernel.meter.summary(purpose="target_usage", snapshot_id=new_snap.snapshot_id)["known_tokens"] == 5

    # Re-opening the run reuses durable Train rollout & filter decision with zero extra evaluations.
    kernel2, _ = make_kernel(tmp_path, token_limit=100)
    rt2 = OrchestrationRuntime(kernel2)
    parent_replay = rt2.rollout("s0:parent-train", root.snapshot_id)
    cand_replay = rt2.rollout("s0:cand-train", new_snap.snapshot_id)
    decision_replay = rt2.compute(
        "s0:filter",
        guard,
        request=FilterInput(
            parent=rt2.view(root.snapshot_id),
            candidate=rt2.view(new_snap.snapshot_id),
            diff=rt2.state.diff(new_snap.snapshot_id, against=root.snapshot_id),
            rollout=parent_replay,
        ),
        target_snapshot_id=new_snap.snapshot_id,
        slot="filter",
        role="filter",
    )
    assert decision_replay == decision
    assert cand_replay.evaluation_id == cand_batch.evaluation_id
    assert len((tmp_path / "eval.log").read_text().splitlines()) == 4


def test_orthogonal_minibatch_stops_cleanly_on_budget_exhaustion(tmp_path):
    kernel, root = make_kernel(tmp_path, token_limit=5)
    rt = OrchestrationRuntime(kernel)
    rt.rollout("s0:parent-train", root.snapshot_id)
    with pytest.raises(BudgetExhausted, match="budget_exhausted"):
        rt.edit(
            "s0:edit",
            root.snapshot_id,
            _StaticEditor(),
            request=EditTask(instruction="improve"),
            origin_parent_id=root.snapshot_id,
        )
    assert kernel.meter.summary(purpose="target_usage")["known_tokens"] == 5
    # Verify legacy probe module is completely removed.
    with pytest.raises(ImportError):
        __import__("corsi.kernel.evaluation.probe")
