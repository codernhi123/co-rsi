# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated unit tests for model/harness co-evolution optimization operators."""

from __future__ import annotations

import json

import pytest

from corsi.algorithm.model_harness_rsi.operators.optimize.component_rca import ComponentOptimize
from corsi.algorithm.model_harness_rsi.operators.optimize.model_recipe_optimizer import (
    _compile_weighted_dataset,
    _synthesize_or_mine_hard_samples,
)
from corsi.contracts.interfaces import OptimizeContext
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding
from corsi.orchestration.operator.shared.file_operations import FileOperationError
from tests.unit_tests.orchestration.common.operators.component_workspace import config, workspace
from tests.unit_tests.orchestration.common.operators.resource_responses import Model, context

pytestmark = pytest.mark.unit


def test_component_optimize_retries_once_on_file_operation_error_with_clean_rollback(tmp_path) -> None:
    store, root, scope = workspace(tmp_path)
    bad_batch = json.dumps(
        {
            "operations": [
                {"op": "write", "path": "runtime/agent.py", "content": "answer = 'dirty'\n"},
                {"op": "replace", "path": "runtime/agent.py", "old_text": "DOES_NOT_EXIST", "new_text": "x"},
            ]
        }
    )
    good_batch = json.dumps(
        {
            "operations": [
                {
                    "op": "replace",
                    "path": "runtime/agent.py",
                    "old_text": "answer = 'old'",
                    "new_text": "answer = 'fixed'",
                }
            ]
        }
    )
    model = Model([bad_batch, good_batch])
    recorded: dict = {}
    ctx = context(model, recorded)
    finding = DiagnosticFinding("obs", "hyp", ("t1",), ("runtime/agent.py",), ("code",), "")
    with store.edit(root, scope) as candidate:
        ComponentOptimize(**config(edit_budget=4)).optimize(
            candidate, DiagnosisReport(root.snapshot_id, "Train diag", (finding,)), ctx
        )
        assert candidate.read_bytes("runtime/agent.py") == b"answer = 'fixed'\n"
    assert len(model.requests) == 2
    assert "old_text must match exactly once" in recorded["component-patch-retry"]["reason"]
    assert recorded["component-patch-retry-succeeded"]["attempt"] == 2
    assert "Patch Retry Correction" in model.requests[1]["messages"][0]["content"]

    model2 = Model([bad_batch, bad_batch])
    with store.edit(root, scope) as candidate:
        with pytest.raises(FileOperationError, match="runtime/agent.py: old_text must match exactly once"):
            ComponentOptimize(**config(edit_budget=4)).optimize(
                candidate, DiagnosisReport(root.snapshot_id, "Train diag", (finding,)), context(model2, {})
            )
        assert candidate.read_bytes("runtime/agent.py") == b"answer = 'old'\n"

    assert len(model2.requests) == 2


def test_model_recipe_optimizer_stratified_sampling_and_synthesis_fallback():
    pool: list[dict] = []
    for i in range(500):
        pool.append(
            {
                "sample_id": f"t1-{i}",
                "tier": "tier1",
                "category": "general_choice",
                "prompt": f"T1 item {i}",
                "candidates": ["A", "B"],
                "gold_index": 0,
            }
        )
    for i in range(300):
        pool.append(
            {
                "sample_id": f"t2-{i}",
                "tier": "tier2",
                "category": "tool_selection",
                "prompt": f"T2 item {i}",
                "candidates": ["A", "B"],
                "gold_index": 1,
                "label_type": "soft" if i % 2 == 0 else "hard",
            }
        )
    for i in range(200):
        pool.append(
            {
                "sample_id": f"t3-{i}",
                "tier": "tier3",
                "category": "D2",
                "prompt": f"T3 item {i}",
                "candidates": ["A", "B"],
                "gold_index": 1,
            }
        )

    compiled = _compile_weighted_dataset(
        pool,
        {"general_choice": 0.5, "tool_selection": 2.0, "D2": 2.5},
        max_samples=100,
        seed_key="attempt-1:optimize",
    )
    assert len(compiled) == 100
    counts = {}
    for row in compiled:
        counts[row["category"]] = counts.get(row["category"], 0) + 1
    assert set(counts) == {"general_choice", "tool_selection", "D2"}
    assert counts["D2"] > counts["general_choice"]
    assert counts["tool_selection"] > counts["general_choice"]

    ctx_no_model = OptimizeContext(call_id="attempt-1:optimize")
    mined, stats = _synthesize_or_mine_hard_samples(
        pool_records=pool,
        synthesis_requests=[{"slice_key": "tool_selection", "never_solved_count": 3}],
        max_samples=8,
        ctx=ctx_no_model,
    )
    assert stats["mode"] == "reservoir_mining_fallback"
    assert len(mined) == 8
    assert all(m["category"] == "tool_selection" for m in mined)
    assert any(m.get("label_type") == "soft" for m in mined)

    class _FakeModel:
        async def invoke(self, *, messages, **kwargs):
            return {
                "content": json.dumps(
                    [
                        {
                            "category": "D2",
                            "prompt": "Missing salary column in payroll table: ask or drop?",
                            "candidates": ["Ask clarification", "Drop silently"],
                            "gold_index": 0,
                        }
                    ]
                )
            }

    ctx_with_model = OptimizeContext(call_id="attempt-2:optimize", model=_FakeModel())
    synth, synth_stats = _synthesize_or_mine_hard_samples(
        pool_records=pool,
        synthesis_requests=[{"slice_key": "D2", "never_solved_count": 2}],
        max_samples=4,
        ctx=ctx_with_model,
    )
    assert synth_stats["mode"] == "worker_llm"
    assert len(synth) == 1
    assert synth[0]["category"] == "D2"
    assert synth[0]["source"] == "worker_llm_synthesis"
