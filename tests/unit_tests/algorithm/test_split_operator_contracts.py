# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contract tests for split readonly operators, selectors, gates, and example YAMLs."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.ahe.operators.diagnose.ahe_debugger import AHEDebugger
from corsi.algorithm.ahe.operators.gate.ahe_attribution_gate import AHEAttributionGate
from corsi.algorithm.arbor.operators.diagnose.arbor_decider import ArborDecider
from corsi.algorithm.arbor.operators.diagnose.arbor_distiller import ArborDistiller, _deterministic_insight
from corsi.algorithm.arbor.operators.diagnose.arbor_propagator import ArborPropagator
from corsi.algorithm.autosaddler.operators.diagnose.autosaddler_evolver import AutoSaddlerEvolver
from corsi.algorithm.autosaddler.operators.diagnose.autosaddler_reflector import AutoSaddlerReflector
from corsi.algorithm.darwinx.operators.diagnose.darwinx_merge_planner import DarwinXMergePlanner
from corsi.algorithm.darwinx.operators.diagnose.darwinx_verdict import DarwinXVerdictJudge
from corsi.algorithm.dgm.operators.diagnose.dgm_reflection import (
    _ancestor_patches_from_state as dgm_ancestor_patches,
)
from corsi.algorithm.dgm.operators.select.dgm_archive_selector import DGMArchiveSelector
from corsi.algorithm.gepa.operators.rollout.gepa_minibatch_sampler import GEPAMinibatchSampler
from corsi.algorithm.harness2.operators.diagnose.harness2_blind_selector import Harness2BlindSelector
from corsi.algorithm.harness2.operators.diagnose.harness2_composer import Harness2Composer
from corsi.algorithm.harness2.operators.diagnose.harness2_consolidator import Harness2Consolidator
from corsi.algorithm.harness2.operators.diagnose.harness2_reflector import Harness2Reflector
from corsi.algorithm.hyperagents.operators.diagnose.hyperagents_meta_reflect import (
    _ancestor_patches_from_state as hyper_ancestor_patches,
)
from corsi.algorithm.hyperagents.operators.select.hyperagents_parent_selector import (
    HyperAgentsParentSelector,
)
from corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_diff_reviewer import (
    ModularRSIDiffReviewer,
)
from corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_efficiency_analyzer import (
    ModularRSIEfficiencyAnalyzer,
)
from corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_integration_analyzer import (
    ModularRSIIntegrationAnalyzer,
)
from corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_merge_analyzer import (
    ModularRSIMergeAnalyzer,
)
from corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_module_router import (
    ModularRSIModuleRouter,
)
from corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_proposal_clusterer import (
    ModularRSIProposalClusterer,
)
from corsi.algorithm.rrsi.operators.optimize.rrsi_patch import experience_history
from corsi.contracts.models import (
    CandidateRecord,
    DecisionSummary,
    GateInput,
    OperatorContext,
    SelectInput,
    TrainTask,
    ValScore,
    VersionSummary,
)
from corsi.contracts.validation import InvalidEvaluationResult

_ROOT = Path(__file__).resolve().parents[3]

_SPLIT_LLM_READONLY_OPERATORS = (
    ArborPropagator,
    ArborDistiller,
    ArborDecider,
    AutoSaddlerEvolver,
    AutoSaddlerReflector,
    DarwinXMergePlanner,
    DarwinXVerdictJudge,
    Harness2Composer,
    Harness2BlindSelector,
    Harness2Reflector,
    Harness2Consolidator,
    ModularRSIEfficiencyAnalyzer,
    ModularRSIModuleRouter,
    ModularRSIProposalClusterer,
    ModularRSIDiffReviewer,
    ModularRSIIntegrationAnalyzer,
    ModularRSIMergeAnalyzer,
)


@pytest.mark.parametrize("operator_cls", _SPLIT_LLM_READONLY_OPERATORS)  # test-lint: allow-large-table (completeness sweep over all built-in split LLM readonly operators)
def test_split_llm_readonly_operators_use_subprocess_mode(operator_cls):
    assert operator_cls.permission == "readonly"
    assert operator_cls.execution_mode == "subprocess"


def test_dgm_and_hyperagents_selectors_respect_versions_subset_and_scratch_count():
    rec_a = CandidateRecord(
        snapshot_id="snap-a",
        base_snapshot_id="root",
        origin_parent_id="root",
        step_key="a",
        tier="retained",
        outcome="retained",
        train_task_scores={"t1": 0.9},
        child_scratch_count=100,
    )
    rec_b = CandidateRecord(
        snapshot_id="snap-b",
        base_snapshot_id="root",
        origin_parent_id="root",
        step_key="b",
        tier="retained",
        outcome="retained",
        train_task_scores={"t1": 0.9},
        child_scratch_count=0,
    )
    rec_c = CandidateRecord(
        snapshot_id="snap-c",
        base_snapshot_id="root",
        origin_parent_id="root",
        step_key="c",
        tier="retained",
        outcome="retained",
        train_task_scores={"t1": 1.0},
        child_scratch_count=0,
    )
    records = (rec_a, rec_b, rec_c)
    state = SimpleNamespace(
        records=lambda **_: records,
        val_score=lambda snap_id: None,
    )
    ctx = OperatorContext(call_id="sel", config={"primary_metric": "score"}, state=state)

    subset_req = SelectInput(versions=(VersionSummary(snapshot_id="snap-a", val_score=0.9),))
    assert DGMArchiveSelector(method="best", seed=1).run(subset_req, ctx).parent_id == "snap-a"
    assert HyperAgentsParentSelector(method="best", seed=1).run(subset_req, ctx).parent_id == "snap-a"

    pair_req = SelectInput(
        versions=(
            VersionSummary(snapshot_id="snap-a", val_score=0.9),
            VersionSummary(snapshot_id="snap-b", val_score=0.9),
        )
    )
    dgm_picks = [
        DGMArchiveSelector(method="score_child_prop", seed=seed).run(pair_req, ctx).parent_id
        for seed in range(50)
    ]
    hyper_picks = [
        HyperAgentsParentSelector(method="score_child_prop", child_penalty_mode="inverse", seed=seed)
        .run(pair_req, ctx)
        .parent_id
        for seed in range(50)
    ]
    assert dgm_picks.count("snap-b") > dgm_picks.count("snap-a")
    assert hyper_picks.count("snap-b") > hyper_picks.count("snap-a")
    assert "snap-c" not in dgm_picks
    assert "snap-c" not in hyper_picks


def test_state_record_key_error_is_guarded():
    class MissingRecordState:
        @staticmethod
        def record(_snapshot_id):
            raise KeyError("missing snapshot")

    missing = MissingRecordState()
    assert dgm_ancestor_patches(missing, "snap-missing") == ()
    assert hyper_ancestor_patches(missing, "snap-missing") == ()

    sampler = GEPAMinibatchSampler(minibatch_size=2, seed=7)
    tasks = (TrainTask("t1", "q1"), TrainTask("t2", "q2"), TrainTask("t3", "q3"))
    ctx = OperatorContext(call_id="roll", config={"seed": 7, "step": 0}, state=missing)
    plan = sampler.plan_rollout(VersionSummary(snapshot_id="snap-missing"), tasks, (), ctx)
    assert len(plan.task_ids) == 2


def test_ahe_attribution_gate_handles_val_score_and_conditions_mismatch():
    manifest = {
        "changes": [
            {
                "path": "prompts/system.md",
                "predicted_fix_tasks": ["t1"],
                "risk_tasks": ["t2"],
            }
        ]
    }
    recorded = {}
    ctx = OperatorContext(
        call_id="gate",
        config={"primary_metric": "score"},
        record=recorded.__setitem__,
    )
    parent = ValScore(
        snapshot_id="p",
        evaluation_id="e-p",
        metrics={"score": 0.5},
        conditions_id="cond-1",
        per_task_scores={"t1": 0.0, "t2": 1.0},
    )
    candidate = ValScore(
        snapshot_id="c",
        evaluation_id="e-c",
        metrics={"score": 1.0},
        conditions_id="cond-1",
        per_task_scores={"t1": 1.0, "t2": 1.0},
    )
    req = GateInput(candidate_val=candidate, parent_val=parent, stage_notes={"manifest": manifest})
    decision = AHEAttributionGate().run(req, ctx)
    assert decision.accepted is True
    assert recorded["ahe-attribution"]["changes"][0]["verdict"] == "EFFECTIVE"

    mismatch = ValScore(
        snapshot_id="c2",
        evaluation_id="e-c2",
        metrics={"score": 1.0},
        conditions_id="cond-2",
        per_task_scores={"t1": 1.0, "t2": 1.0},
    )
    bad_req = GateInput(candidate_val=mismatch, parent_val=parent, stage_notes={"manifest": manifest})
    with pytest.raises(InvalidEvaluationResult, match="conditions_id mismatch"):
        AHEAttributionGate().run(bad_req, ctx)


def test_redacted_gate_reason_fallbacks_in_arbor_and_ahe():
    rec = CandidateRecord(
        snapshot_id="s-1",
        base_snapshot_id="root",
        origin_parent_id="root",
        step_key="step-1",
        tier="scratch",
        outcome="rejected_by_gate",
        gate_summary=DecisionSummary(slot="gate", accepted=False, action="reject", reason=""),
    )
    insight = _deterministic_insight(rec)
    assert "reject" in insight.summary

    state = SimpleNamespace(
        records=lambda **_: (rec,),
        insights=lambda **_: (),
    )
    recorded = {}
    ctx = OperatorContext(call_id="dbg", config={"primary_metric": "score"}, state=state, record=recorded.__setitem__)
    parent = SimpleNamespace(snapshot_id="root")
    AHEDebugger().diagnose(parent, {"items": []}, ctx)
    assert recorded["ahe-evidence"]["declined_edits"][0]["problem"] == "reject"

    rec_no_action = CandidateRecord(
        snapshot_id="s-2",
        base_snapshot_id="root",
        origin_parent_id="root",
        step_key="step-2",
        tier="scratch",
        outcome="rejected_by_gate",
        gate_summary=DecisionSummary(slot="gate", accepted=False, action="", reason=""),
    )
    assert "rejected" in _deterministic_insight(rec_no_action).summary


def test_rrsi_experience_history_strips_val_metrics_from_dict_rows():
    rows = [
        {
            "attempt_id": "attempt-1",
            "parent_id": "root",
            "candidate_id": "c-1",
            "status": "rejected_gate",
            "evaluations": [
                {"evaluation_id": "e-val", "split": "val", "metrics": {"score": 0.99}},
                {"evaluation_id": "e-test", "split": "test", "metrics": {"answer": 42}},
            ],
        }
    ]
    history = experience_history(rows)
    entry = history["records"][0]
    assert entry == {
        "attempt_id": "attempt-1",
        "parent_id": "root",
        "candidate_id": "c-1",
        "status": "rejected_gate",
        "gate_accepted": False,
    }
    assert "evaluations" not in entry


def test_updated_example_yamls_declare_split_readonly_roles():
    harness2_yaml = yaml.safe_load(
        (_ROOT / "examples/searchqa/variants/liteagent-searchqa-harness2.yaml").read_text(encoding="utf-8")
    )
    h2_ops = harness2_yaml["orchestrator"]["operators"]
    assert h2_ops["composer"]["use"] == "harness2_composer"
    assert h2_ops["blind_selector"]["use"] == "harness2_blind_selector"
    assert h2_ops["reflector"]["use"] == "harness2_reflector"
    assert h2_ops["consolidator"]["use"] == "harness2_consolidator"

    autosaddler_yaml = yaml.safe_load(
        (_ROOT / "examples/swebench/jiuwenswarm-autosaddler-normal-arm64.yaml").read_text(encoding="utf-8")
    )
    as_ops = autosaddler_yaml["orchestrator"]["operators"]
    assert as_ops["evolver"]["use"] == "autosaddler_evolver"
    assert as_ops["reflector"]["use"] == "autosaddler_reflector"
