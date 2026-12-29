# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for DGM configuration, archive selection and Train-only reflection."""

import json
import math
import random
from types import SimpleNamespace

import pytest

from corsi.algorithm.dgm.config import normalize_config, prepare, staged_task_subsets, validate_loop
from corsi.algorithm.dgm.operators import (
    DGMDiagnose,
    choose_entry,
    choose_parents,
    parent_weights,
    score_weight,
)
from corsi.contracts.models import ScopeView
from corsi.substrate.configuration import ConfigurationError

pytestmark = pytest.mark.unit


def test_normalize_config_defaults_and_validation():
    cfg = normalize_config({})
    assert cfg["choose_method"] == "score_child_prop"
    assert cfg["update_archive"] == "keep_all"
    assert "max_generation" not in cfg
    assert cfg["selfimprove_size"] == 2

    with pytest.raises(ConfigurationError, match="choose_method"):
        normalize_config({"choose_method": "invalid"})
    with pytest.raises(ConfigurationError, match="update_archive"):
        normalize_config({"update_archive": "drop_all"})
    with pytest.raises(ConfigurationError, match="meta_entry_prob"):
        normalize_config({"meta_entry_prob": 1.5})
    with pytest.raises(ConfigurationError, match="shallow_eval"):
        normalize_config({"shallow_eval": "yes"})
    with pytest.raises(ConfigurationError, match="post_improve_diagnose"):
        normalize_config({"post_improve_diagnose": 1})

    cfg = normalize_config({"selfimprove_size": 3, "selfimprove_workers": 2})
    validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}}})
    with pytest.raises(ValueError, match="scheduling"):
        validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 2}}}})


def test_prepare_requires_train_and_val_splits():
    train_only = [SimpleNamespace(task_id="t1", split="train")]
    with pytest.raises(ValueError, match="Train and Validation"):
        prepare({}, tasks=train_only)
    both = [
        SimpleNamespace(task_id="t1", split="train"),
        SimpleNamespace(task_id="v1", split="val"),
    ]
    cfg, _, _ = prepare({"selfimprove_size": 3}, tasks=both)
    assert cfg["selfimprove_size"] == 3
    with pytest.raises(ConfigurationError):
        normalize_config({"max_generation": 3})


def test_staged_task_subsets():
    tasks = [f"t{i}" for i in range(12)]
    small, med, full = staged_task_subsets(
        tasks, normalize_config({"small_eval_size": 3, "medium_eval_size": 7})
    )
    assert small == ("t0", "t1", "t2")
    assert med == ("t3", "t4", "t5", "t6")
    assert full == ("t7", "t8", "t9", "t10", "t11")

    small_s, med_s, full_s = staged_task_subsets(
        tasks, normalize_config({"small_eval_size": 3, "shallow_eval": True})
    )
    assert small_s == ("t0", "t1", "t2")
    assert med_s == ()
    assert full_s == ()

    small_nf, med_nf, full_nf = staged_task_subsets(
        tasks, normalize_config({"small_eval_size": 3, "medium_eval_size": 7, "no_full_eval": True})
    )
    assert small_nf == ("t0", "t1", "t2")
    assert med_nf == ("t3", "t4", "t5", "t6")
    assert full_nf == ()


def test_parent_selection_weights_and_methods():
    assert math.isclose(score_weight(0.5), 0.5, rel_tol=1e-9)
    assert score_weight(0.8) > score_weight(0.2)

    archive = [
        dict(snapshot_id="root", score=0.5, children_count=3),
        dict(snapshot_id="child-a", score=0.5, children_count=0),
        dict(snapshot_id="child-b", score=0.9, children_count=1),
    ]
    weights = parent_weights(archive, "score_child_prop")
    assert weights[1] > weights[0]  # fewer children gets higher weight at equal score
    assert weights[2] > weights[0]

    assert choose_parents(archive, 2, method="best", rng=random.Random(1)) == ["child-b", "root"]
    assert choose_parents(archive, 2, method="no_darwin", rng=random.Random(1)) == ["child-b"]

    first = choose_parents(archive, 4, method="score_child_prop", rng=random.Random(7))
    second = choose_parents(archive, 4, method="score_child_prop", rng=random.Random(7))
    assert first == second


def test_choose_entry_meta_and_unresolved():
    info = dict(
        empty_ids=["e1", "e2"],
        unresolved_ids=["u1", "u2"],
        resolved_ids=["r1"],
        has_context_length_error=True,
    )
    assert choose_entry(info, enable_meta_entries=False, meta_entry_prob=1.0, rng=random.Random(0)) in {"u1", "u2"}
    assert (
        choose_entry(info, enable_meta_entries=True, meta_entry_prob=1.0, rng=random.Random(0))
        == "solve_empty_patches"
    )


def test_dgm_diagnose_parses_structured_json_and_respects_train_only():
    captured = []

    class FakeModel:
        async def invoke(self, *, messages):
            captured.append(messages)
            body = json.dumps(
                dict(
                    log_summarization="Agent missed edge case.",
                    potential_improvements=["Add self-check step", "Improve prompt clarity"],
                    improvement_proposal="Add a self-check step before returning the final answer.",
                    implementation_suggestion="Update prompts/system.md with verification instructions.",
                    problem_description="Add verification guidance to prompts/system.md.",
                )
            )
            return SimpleNamespace(content=f"```json\n{body}\n```", usage_metadata=None, response_model="fake")

    diagnoser = DGMDiagnose(max_evidence_chars=4000)
    parent = ScopeView(snapshot_id="v0", files={"prompts/system.md": b"Solve the task."})
    rollout = {
        "split": "train",
        "items": [
            {
                "task_id": "t1",
                "status": "graded",
                "scores": {"score": 0.0},
                "public_feedback": {"note": "wrong"},
                "calls": [{"stage": "execute", "result": {"output": {"answer": "bad"}}}],
            }
        ],
    }
    ctx = SimpleNamespace(
        call_id="a1",
        config={"primary_metric": "score"},
        llm=FakeModel(),
        record=lambda *_: None,
    )
    from corsi.contracts.models import DiagnoseInput

    req = DiagnoseInput(
        parent=parent,
        rollout=rollout,
        stage_notes=dict(
            entry="t1",
            ancestor_patches=("--- a/prompts/system.md\n+++ b/prompts/system.md\n+Check output.",),
        ),
    )
    report = diagnoser.run(req, ctx)
    assert report.parent_snapshot_id == "v0"
    assert "self-check" in report.summary
    assert len(report.findings) == 1
    assert report.findings[0].observation == "Agent missed edge case."
    assert report.findings[0].task_ids == ("t1",)
    assert "# To Implement" in report.plan
    assert "verification guidance" in report.plan
    assert len(captured) == 1
    assert "prompts/system.md" in captured[0][0]["content"]
    assert "Ancestor Patch 1" in captured[0][0]["content"]


def test_dgm_valid_parent_filtering():
    archive = [
        dict(snapshot_id="root", score=0.2, children_count=0, valid_parent=True),
        dict(snapshot_id="broken", score=0.95, children_count=0, valid_parent=False),
    ]
    assert choose_parents(archive, 1, method="best", rng=random.Random(1)) == ["root"]
    all_invalid = [dict(node, valid_parent=False) for node in archive]
    assert choose_parents(all_invalid, 1, method="best", rng=random.Random(1)) == ["broken"]


def test_dgm_candidate_worker_error_classification():
    from corsi.adapters.worker.agent import CandidateWorkerError
    from corsi.algorithm.dgm.orchestrator import _is_candidate_worker_error
    from corsi.kernel.dispatch.worker import ExecutionFailed

    assert _is_candidate_worker_error(CandidateWorkerError("syntax")) is True
    assert _is_candidate_worker_error(
        ExecutionFailed({"status": "failed", "failure_kind": "CandidateWorkerError", "reason": "boom"})
    ) is True
    assert _is_candidate_worker_error(
        ExecutionFailed({"status": "failed", "failure_kind": "ValueError", "reason": "infra fail"})
    ) is False
    assert _is_candidate_worker_error(ValueError("bad format")) is False


def test_dgm_diagnose_excludes_meta_entry_from_finding_task_ids():
    from corsi.contracts.models import DiagnoseInput
    from corsi.contracts.validation import validate_diagnosis

    class FakeModel:
        async def invoke(self, *, messages):
            body = json.dumps(
                dict(
                    log_summarization="Stochastic failures observed.",
                    improvement_proposal="Tighten instruction determinism.",
                    implementation_suggestion="Update prompts/system.md.",
                    problem_description="Reduce output variance.",
                )
            )
            return SimpleNamespace(content=body, usage_metadata=None, response_model="fake")

    parent = ScopeView(snapshot_id="v0", files={"prompts/system.md": b"Solve the task."})
    rollout = {
        "split": "train",
        "conditions": {"tasks": [["t1", "h1"]]},
        "items": [{"task_id": "t1", "status": "graded", "scores": {"score": 0.0}}],
    }
    ctx = SimpleNamespace(
        call_id="a1",
        config={"primary_metric": "score", "entry": "solve_stochasticity"},
        llm=FakeModel(),
        record=lambda *_: None,
    )
    report = DGMDiagnose(max_evidence_chars=4000).run(DiagnoseInput(parent=parent, rollout=rollout), ctx)
    assert report.findings[0].task_ids == ()
    validate_diagnosis(report, parent_id="v0", task_ids=("t1",), paths=("prompts/system.md",))
