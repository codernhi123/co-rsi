# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for Meta-Harness config, Pareto frontier, experience FS and operators."""

import json
from types import SimpleNamespace

import pytest

from corsi.algorithm.meta_harness.config import normalize_config, prepare, validate_loop
from corsi.algorithm.meta_harness.experience_fs import (
    build_post_eval_report,
    materialize_experience_dir,
    render_experience_for_prompt,
)
from corsi.algorithm.meta_harness.operators.diagnose.meta_harness_diagnose import (
    MetaHarnessDiagnose,
)
from corsi.algorithm.meta_harness.operators.optimize.meta_harness_agentic_proposer import (
    MetaHarnessAgenticProposer,
    parse_proposal_block,
)
from corsi.algorithm.meta_harness.pareto import build_frontier_document, compute_pareto_frontier
from corsi.algorithm.meta_harness.prompt_templates import slot_focus_hint
from corsi.contracts.models import DiagnoseInput, OperatorContext, ScopeView
from corsi.contracts.validation import validate_diagnosis


def test_config_validation_and_prepare():
    cfg = normalize_config({})
    assert "max_iterations" not in cfg
    assert cfg["candidates_per_iteration"] == 2
    assert cfg["pareto_mode"] == "accuracy_cost"
    assert cfg["proposer_info_mode"] == "full"

    with pytest.raises(ValueError, match="parent_selection"):
        normalize_config({"parent_selection": "unknown"})
    with pytest.raises(ValueError, match="pareto_mode"):
        normalize_config({"pareto_mode": "invalid"})
    with pytest.raises(ValueError, match="proposer_info_mode"):
        normalize_config({"proposer_info_mode": "none"})
    with pytest.raises(ValueError, match="anti_parameter_tuning"):
        normalize_config({"anti_parameter_tuning": "yes"})
    with pytest.raises(ValueError, match="max_workers"):
        validate_loop(
            normalize_config({"max_workers": 2}),
            {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}}},
        )
    validate_loop(
        normalize_config({"max_workers": 2}),
        {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}}},
    )

    with pytest.raises(ValueError, match="train"):
        prepare({}, operators={}, tasks=[SimpleNamespace(split="val")])
    with pytest.raises(ValueError, match="val"):
        prepare({}, operators={}, tasks=[SimpleNamespace(split="train")])
    with pytest.raises(ValueError, match="smoke_eval_size"):
        prepare(
            {"smoke_eval_size": 3},
            operators={},
            tasks=[SimpleNamespace(split="train"), SimpleNamespace(split="train"), SimpleNamespace(split="val")],
        )


def test_pareto_frontier_accuracy_cost_and_single():
    entries = [
        dict(name="base", snapshot_id="s0", score=0.4, avg_cost=100.0, per_task={"t1": 0.4, "t2": 0.4}),
        dict(name="cheap_good", snapshot_id="s1", score=0.6, avg_cost=50.0, per_task={"t1": 0.8, "t2": 0.4}),
        dict(name="expensive_best", snapshot_id="s2", score=0.8, avg_cost=200.0, per_task={"t1": 0.8, "t2": 0.8}),
        dict(name="dominated", snapshot_id="s3", score=0.5, avg_cost=120.0, per_task={"t1": 0.5, "t2": 0.5}),
    ]
    pareto = compute_pareto_frontier(entries, direction="maximize", mode="accuracy_cost")
    assert [e["name"] for e in pareto] == ["expensive_best", "cheap_good"]

    single = compute_pareto_frontier(entries, direction="maximize", mode="single")
    assert [e["name"] for e in single] == ["expensive_best"]

    frontier = build_frontier_document(entries, direction="maximize", mode="accuracy_cost")
    assert frontier["_best"]["candidate"] == "expensive_best"
    assert [row["candidate"] for row in frontier["_pareto"]] == ["expensive_best", "cheap_good"]
    assert frontier["t2"]["best_candidate"] == "expensive_best"

    # Minimize direction
    min_pareto = compute_pareto_frontier(entries, direction="minimize", mode="accuracy_cost")
    assert [e["name"] for e in min_pareto] == ["base", "cheap_good"]


def test_experience_materialization_and_ablation_modes(tmp_path):
    payload = dict(
        info_mode="full",
        direction="maximize",
        pareto_mode="accuracy_cost",
        frontier={"_best": {"candidate": "c1", "score": 0.7}},
        evolution_summary=[{"iteration": 1, "candidate": "c1", "score": 0.7, "axis": "exploitation"}],
        reports={"iter_001": build_post_eval_report(1, best_before=0.4, best_after=0.7, outcomes=[])},
        candidates=[
            dict(
                name="c1",
                snapshot_id="snap1",
                iteration=1,
                score=0.7,
                avg_cost=120.0,
                hypothesis="Add structured verification step",
                axis="exploitation",
                changes="Updated system.md",
                components=["verification"],
                per_task={"t1": 0.7},
                source_files={"prompts/system.md": "Verify every claim."},
                traces=[{"task_id": "t1", "score": 0.7, "status": "graded", "public_feedback": "close", "calls": []}],
            )
        ],
    )
    exp_dir = materialize_experience_dir(tmp_path, payload)
    assert (exp_dir / "evolution_summary.jsonl").is_file()
    assert (exp_dir / "frontier.json").is_file()
    assert (exp_dir / "reports" / "iter_001.md").is_file()
    assert (exp_dir / "candidates" / "c1" / "meta.json").is_file()
    assert (exp_dir / "candidates" / "c1" / "source" / "prompts" / "system.md").read_text() == "Verify every claim."
    assert (exp_dir / "candidates" / "c1" / "traces" / "000_t1.json").is_file()

    rendered_full = render_experience_for_prompt(payload, max_chars=20000)
    assert "traces (worst-first)" in rendered_full
    assert "Verify every claim." in rendered_full

    payload_scores_only = dict(payload, info_mode="scores_only")
    rendered_scores = render_experience_for_prompt(payload_scores_only, max_chars=20000)
    assert "traces (worst-first)" not in rendered_scores


def test_meta_harness_diagnose_retry_and_proposal_artifact():
    recorded = {}
    calls = []

    def fake_ask(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return "not valid json"
        return json.dumps(
            dict(
                hypothesis="Use checklist verification before emitting final answer.",
                axis="exploration",
                mechanism_axis="verification",
                base_candidate="baseline_root",
                failure_evidence=["Missed multi-hop constraint on train-1"],
                components=["checklist", "verification"],
                post_eval_takeaway="Need explicit verification.",
                changes="Add verification checklist to prompts/system.md",
                plan="Rewrite prompts/system.md with a two-pass verification checklist.",
            )
        )

    parent = ScopeView(snapshot_id="root", files={"prompts/system.md": b"Original prompt"})
    ctx = OperatorContext(
        call_id="c1",
        config={},
        record=lambda name, value: recorded.__setitem__(name, value),
        llm=SimpleNamespace(ask=fake_ask),
    )
    req = DiagnoseInput(
        parent=parent,
        rollout={},
        stage_notes=dict(
            experience={"frontier": {}, "evolution_summary": [], "reports": {}, "candidates": [], "info_mode": "full"},
            iteration=1,
            max_iterations=3,
            slot_index=1,
            candidates_per_iteration=2,
            parent_name="baseline_root",
            diagnose_max_attempts=2,
        ),
    )
    op = MetaHarnessDiagnose(max_evidence_chars=8000, max_attempts=2)
    report = op.run(req, ctx)
    validate_diagnosis(report, parent_id=parent.snapshot_id, task_ids=(), paths=tuple(parent.files))
    assert len(calls) == 2
    assert "checklist" in report.plan.lower()
    assert recorded["meta-harness-proposal"]["axis"] == "exploration"
    assert recorded["meta-harness-proposal"]["components"] == ["checklist", "verification"]


def test_agentic_proposer_prepare_session_and_parse_block(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    prompt_file = state / "TASK.md"
    prompt_file.write_text("BASE TASK\n", encoding="utf-8")

    ctx = OperatorContext(call_id="opt")
    meta = dict(
        experience={
            "frontier": {"_best": {"candidate": "root", "score": 0.5}},
            "evolution_summary": [],
            "reports": {},
            "candidates": [],
        },
        slot_index=2,
        candidates_per_iteration=3,
        recent_axes=["exploitation", "exploitation", "exploitation"],
    )
    proposer = MetaHarnessAgenticProposer()
    proposer.prepare_session(tmp_path / "workspace", state, prompt_file, ctx, meta=meta)
    text = prompt_file.read_text(encoding="utf-8")
    assert "Meta-Harness proposer instructions" in text
    assert "Anti-parameter-tuning rules" in text
    assert (state / "experience" / "frontier.json").is_file()

    block = parse_proposal_block('Done.\n<PROPOSAL>{"hypothesis": "h1", "axis": "exploration"}</PROPOSAL>')
    assert block == {"hypothesis": "h1", "axis": "exploration"}
    assert parse_proposal_block("no tag here") is None
    assert "exploration" in slot_focus_hint(1, 1, ["exploitation", "exploitation", "exploitation"])


def test_meta_harness_diagnose_empty_stage_notes_fallback():
    parent = ScopeView(snapshot_id="root", files={"prompts/system.md": b"Base prompt"})
    reply = json.dumps(
        dict(
            hypothesis="Fallback hypothesis.",
            axis="exploitation",
            failure_evidence=["No traces available"],
            components=["prompt"],
            plan="Refine prompt clarity.",
        )
    )
    ctx = OperatorContext(
        call_id="c-empty",
        config={},
        record=lambda _name, _value: None,
        llm=SimpleNamespace(ask=lambda _prompt: reply),
    )
    report = MetaHarnessDiagnose(max_evidence_chars=4000, max_attempts=1).run(
        DiagnoseInput(parent=parent, rollout={}), ctx
    )
    validate_diagnosis(report, parent_id="root", task_ids=(), paths=("prompts/system.md",))
    assert "Fallback hypothesis." in report.summary
