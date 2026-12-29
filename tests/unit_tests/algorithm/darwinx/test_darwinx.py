# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for DarwinX configuration, guards, archive, proposer, and experiment policy."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.darwinx.archive import DarwinXArchive, DarwinXNode, build_fixed_panel, classify_node
from corsi.algorithm.darwinx.config import normalize_config, prepare, validate_loop
from corsi.algorithm.darwinx.guards import (
    HarnessComplexity,
    build_self_contrast_block,
    classify_diff_surface,
    classify_failure_mode,
    is_complexity_reduced,
    measure_complexity,
    scan_anti_cheat,
    scan_locality,
    scan_overfitting,
    specialist_preserved,
    summarize_failure_themes,
    summarize_task_deltas,
    tier_tasks,
)
from corsi.algorithm.darwinx.operators.diagnose import (
    DarwinXAnalyzer,
    DarwinXMergePlanner,
    DarwinXVerdictJudge,
)
from corsi.algorithm.darwinx.operators.select.darwinx_complementary_selector import DarwinXComplementarySelector
from corsi.algorithm.darwinx.orchestrator import (
    _can_qd_archive,
    _confirm_plan,
    _risk_class_downgrade,
    _scalar_verdict,
)
from corsi.application.evolution import compile_policy
from corsi.application.experiment import load_experiment
from corsi.application.native_methods import completed, method_recipe
from corsi.contracts.models import DiagnoseInput
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


# ── Configuration & Loop Validation ─────────────────────────────────────────


def test_normalize_config_defaults_and_coupled_invariants():
    cfg = normalize_config({})
    assert cfg["total_steps"] == 6
    assert cfg["merge_every"] == 3
    assert cfg["parent_strategy"] == "mixed_high_score"
    assert cfg["qd_archive"] is True

    with pytest.raises(ValueError, match="fixed_eval_panel"):
        normalize_config({"defer_node_full_eval": True, "fixed_eval_panel": False})

    with pytest.raises(ValueError, match="merge_every"):
        normalize_config({"total_steps": 3, "merge_every": 3})

    with pytest.raises(ValueError, match="consolidate_enabled"):
        normalize_config({"consolidate_force_k": 2, "consolidate_enabled": False})

    with pytest.raises(ValueError, match="consolidate_enabled"):
        normalize_config({"consolidate_on_bloat": True, "consolidate_enabled": False})

    with pytest.raises(ValueError, match="additive nodes"):
        normalize_config(
            {
                "prune_enabled": True,
                "prune_rate": 0.9,
                "consolidate_enabled": True,
                "consolidate_rate_late": 0.5,
            }
        )

    with pytest.raises(ValueError, match="parent_strategy"):
        normalize_config({"parent_strategy": "invalid_strategy"})


def test_validate_loop_enforces_scheduling_capacity():
    cfg = normalize_config({"max_workers": 2})
    with pytest.raises(ValueError, match="loop.scheduling"):
        validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 2}}}})
    with pytest.raises(ValueError, match="loop.scheduling"):
        validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 1}}}})

    validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 2}}}})
    validate_loop(normalize_config({"max_workers": 1}), {})


def test_prepare_checks_splits_and_panel_size():
    train_tasks = [SimpleNamespace(split="train", task_id=f"t-{i}") for i in range(4)]
    val_tasks = [SimpleNamespace(split="val", task_id="v-1")]
    with pytest.raises(ValueError, match="non-empty train"):
        prepare({}, operators={}, tasks=val_tasks)
    with pytest.raises(ValueError, match="non-empty val"):
        prepare({}, operators={}, tasks=train_tasks)
    with pytest.raises(ValueError, match="eval_panel_size"):
        prepare({"eval_panel_size": 10}, operators={}, tasks=[*train_tasks, *val_tasks])

    cfg, meta, ok = prepare({"eval_panel_size": 3}, operators={}, tasks=[*train_tasks, *val_tasks])
    assert ok is True
    assert cfg["eval_panel_size"] == 3
    assert "search" in meta


# ── Static Guards, Complexity, Failure Themes, Self-Contrast ────────────────


def test_anti_cheat_overfit_and_locality_guards():
    cheat_diff = (
        "diff --git a/tests/verify.py b/tests/verify.py\n"
        "deleted file mode 100644\n"
        "--- a/tests/verify.py\n"
        "+++ /dev/null\n"
        "-assert True\n"
        "diff --git a/prompts/system.md b/prompts/system.md\n"
        "--- a/prompts/system.md\n"
        "+++ b/prompts/system.md\n"
        "+if task_id == 'secret': return EXPECTED_ANSWER\n"
    )
    cheat_hits = scan_anti_cheat(cheat_diff)
    assert len(cheat_hits) >= 2

    overfit_diff = (
        "diff --git a/prompts/system.md b/prompts/system.md\n"
        "--- a/prompts/system.md\n"
        "+++ b/prompts/system.md\n"
        "+Handle task_alpha_99 specially\n"
        "+if task_name == 'foo': pass\n"
    )
    of_hits = scan_overfitting(overfit_diff, claimed_tasks=["task_alpha_99"])
    assert {h.kind for h in of_hits} >= {"task_name", "narrowing_conditional"}

    # Broad shared-core modification exceeds budget, while new file gets larger budget
    core_lines = "\n".join(f"+line_{i} = {i}" for i in range(50))
    mod_core_diff = (
        "diff --git a/runtime/agent.py b/runtime/agent.py\n"
        "--- a/runtime/agent.py\n+++ b/runtime/agent.py\n"
        f"{core_lines}\n"
    )
    assert scan_locality(
        mod_core_diff,
        max_deletions=40,
        shared_core_churn_budget=40,
        new_core_file_churn_budget=250,
        skill_markers=["skills/"],
        shared_core_paths=["runtime/"],
    )

    new_core_diff = (
        "diff --git a/runtime/helper.py b/runtime/helper.py\n"
        "new file mode 100644\n--- /dev/null\n+++ b/runtime/helper.py\n"
        f"{core_lines}\n"
    )
    assert not scan_locality(
        new_core_diff,
        max_deletions=40,
        shared_core_churn_budget=40,
        new_core_file_churn_budget=250,
        skill_markers=["skills/"],
        shared_core_paths=["runtime/"],
    )

    skill_diff = (
        "diff --git a/skills/verify/SKILL.md b/skills/verify/SKILL.md\n"
        "--- /dev/null\n+++ b/skills/verify/SKILL.md\n+Verify outputs.\n"
    )
    prompt_diff = (
        "diff --git a/prompts/system.md b/prompts/system.md\n"
        "--- a/prompts/system.md\n+++ b/prompts/system.md\n+Always double check.\n"
    )
    assert classify_diff_surface(skill_diff, skill_markers=["skills/"], shared_core_paths=["runtime/"]) == "skill"
    assert classify_diff_surface(prompt_diff, skill_markers=["skills/"], shared_core_paths=["runtime/"]) == "prompt"
    assert classify_diff_surface(mod_core_diff, skill_markers=["skills/"], shared_core_paths=["runtime/"]) == "code"
    assert (
        classify_diff_surface(
            skill_diff + "\n" + prompt_diff,
            skill_markers=["skills/"],
            shared_core_paths=["runtime/"],
        )
        == "mixed"
    )


def test_complexity_failure_themes_self_contrast_and_specialist_contract():
    before = measure_complexity(
        {
            "runtime/loop.py": b"if a:\n    if b:\n        return 1\n    return 2\n",
            "prompts/system.md": b"Line 1\nLine 2\n",
        }
    )
    after = measure_complexity(
        {
            "runtime/loop.py": b"if a:\n    return 1\nreturn 2\n",
            "prompts/system.md": b"Line 1\nLine 2\n",
        }
    )
    assert before.branches == 2
    assert after.branches == 1
    assert is_complexity_reduced(before, after)
    # Branch reduction alone counts as simplification even if readable lines grow slightly.
    fewer_branches = HarnessComplexity(files=2, code_loc=before.code_loc + 1, prompt_loc=2, branches=1)
    assert is_complexity_reduced(before, fewer_branches)
    assert not is_complexity_reduced(after, HarnessComplexity(files=2, code_loc=10, prompt_loc=2, branches=3))

    assert classify_failure_mode(1.0, pass_threshold=1.0, error="", trace_text="") == "solved"
    assert (
        classify_failure_mode(0.0, pass_threshold=1.0, error="AgentTimeout", trace_text="pip install torch")
        == "timeout-setup"
    )
    assert classify_failure_mode(0.0, pass_threshold=1.0, error="", trace_text="done") == "wrong-output"

    tally, digest = summarize_failure_themes(
        [
            {"task_id": "t-1", "score": 0.0, "error": "", "trace": "wrong"},
            {"task_id": "t-2", "score": 0.0, "error": "timed out", "trace": "apt-get install pkg"},
        ],
        pass_threshold=1.0,
    )
    assert tally["wrong-output"] == 1
    assert tally["timeout-setup"] == 1
    assert "wrong-output" in digest and "timeout-setup" in digest

    contrast = build_self_contrast_block(
        ["t-flaky", "t-wall"],
        {
            "t-flaky": [
                {"score": 1.0, "trace": "checked schema and verified output"},
                {"score": 0.0, "trace": "skipped verification"},
            ],
            "t-wall": [{"score": 0.0, "trace": "failed"}],
        },
        pass_threshold=1.0,
    )
    assert "t-flaky" in contrast
    assert "t-wall" not in contrast

    core, periphery, _ = tier_tasks(
        ["t-stable", "t-flaky"],
        {
            "t-stable": {"evals": 5, "failures": 0, "regressions": 0},
            "t-flaky": {"evals": 5, "failures": 3, "regressions": 2},
        },
        fragility_cutoff=0.35,
    )
    assert core == ["t-stable"]
    assert periphery == ["t-flaky"]
    ok_trade, lost = specialist_preserved({"t-stable", "t-new1", "t-new2"}, core, periphery, gained_count=2)
    assert ok_trade is True and lost == []
    bad_trade, lost_core = specialist_preserved({"t-flaky", "t-new1"}, core, periphery, gained_count=2)
    assert bad_trade is False and lost_core == ["t-stable"]


# ── Archive, Parent Selection, Task Pool, Variant Lottery, Recombination ────


def test_archive_selection_classification_and_recombination():
    archive = DarwinXArchive(root_id="root")
    root = DarwinXNode(
        node_id="root",
        snapshot_id="snap-root",
        parent_id=None,
        attempt_id=None,
        status="completed",
        node_class="root",
        variant_kind="ROOT",
        score=0.25,
        net_gain=0.0,
        cumulative_gain=0.0,
        bounded_regression=0.0,
        solved_tasks=["t-1"],
        failed_tasks=["t-2", "t-3", "t-4"],
        task_rates={"t-1": 1.0, "t-2": 0.0, "t-3": 0.0, "t-4": 0.0},
        complexity={"total_loc": 20, "branches": 2},
        created_step=0,
    )
    spec_a = DarwinXNode(
        node_id="node-1",
        snapshot_id="snap-1",
        parent_id="root",
        attempt_id="attempt-1",
        status="completed",
        node_class="improver",
        variant_kind="ADDITIVE",
        score=0.50,
        net_gain=1.0,
        cumulative_gain=1.0,
        bounded_regression=0.0,
        solved_tasks=["t-1", "t-2"],
        failed_tasks=["t-3", "t-4"],
        task_rates={"t-1": 1.0, "t-2": 1.0, "t-3": 0.0, "t-4": 0.0},
        created_step=1,
    )
    spec_b = DarwinXNode(
        node_id="node-2",
        snapshot_id="snap-2",
        parent_id="root",
        attempt_id="attempt-2",
        status="archived",
        node_class="specialist",
        variant_kind="ADDITIVE",
        score=0.25,
        net_gain=0.0,
        cumulative_gain=0.0,
        bounded_regression=1.0,
        solved_tasks=["t-3"],
        failed_tasks=["t-1", "t-2", "t-4"],
        task_rates={"t-1": 0.0, "t-2": 0.0, "t-3": 1.0, "t-4": 0.0},
        created_step=2,
    )
    poison = DarwinXNode(
        node_id="node-3",
        snapshot_id="snap-3",
        parent_id="root",
        attempt_id="attempt-3",
        status="poisoned",
        node_class="poisoned",
        variant_kind="ADDITIVE",
        score=1.0,
        net_gain=3.0,
        cumulative_gain=3.0,
        bounded_regression=0.0,
        solved_tasks=["t-1", "t-2", "t-3", "t-4"],
        created_step=3,
    )
    for node in (root, spec_a, spec_b, poison):
        archive.add_node(node)

    # Round-trip serialization preserves archive state
    restored = DarwinXArchive.from_dict(archive.to_dict())
    assert set(restored.nodes) == {"root", "node-1", "node-2", "node-3"}

    # Exploit chooses highest cumulative gain in steering set (never poisoned)
    picked, mode = restored.select_parent_mixed(step_key="seed=42:step=4", broaden_prob=0.0, parent_deepest_p=0.0)
    assert picked.node_id == "node-1" and mode == "exploit"

    # Recombination finds complementary pair (node-1 + node-2), never poisoned or root
    group = restored.select_merge_group(max_parents=2)
    assert group is not None
    primary, secondaries = group
    assert primary.node_id == "node-1"
    assert [s.node_id for s in secondaries] == ["node-2"]

    # Already attempted pairs are excluded
    restored.mark_merge_attempted(["node-1", "node-2"])
    assert restored.select_merge_group(max_parents=2) is None

    # Classification matches Figure 3 taxonomy
    assert classify_node({"t-1", "t-2"}, {"t-1"}, {"t-1", "t-2"}) == "improver"
    assert classify_node({"t-1"}, {"t-1"}, {"t-1"}) == "neutral"
    assert classify_node(set(), {"t-1"}, {"t-1"}) == "stepping_stone"
    assert classify_node({"t-3"}, {"t-1"}, {"t-1", "t-2"}) == "specialist"
    assert classify_node({"t-1", "t-2"}, {"t-1"}, {"t-1"}, is_poisoned=True) == "poisoned"

    # Fixed panel deterministic
    panel1 = build_fixed_panel(("t-1", "t-2", "t-3", "t-4"), 2, 42)
    panel2 = build_fixed_panel(("t-1", "t-2", "t-3", "t-4"), 2, 42)
    assert panel1 == panel2 and len(panel1) == 2

    # Scheduled consolidate_force_k fires after k consecutive accepted additive nodes
    cfg = normalize_config({"consolidate_enabled": True, "consolidate_force_k": 1})
    assert restored.draw_variant_kind("node-1", "step=5", cfg) == "CONSOLIDATE"

    # Task stats only include confirmed completed nodes (archived/poisoned excluded)
    assert restored.task_stats["t-3"]["evals"] == 2  # root + node-1 only (node-2 archived, node-3 poisoned)

    # Archived MERGE children are excluded from eligible_population; PRUNE resets consecutive_additive_count
    archived_merge = DarwinXNode(
        node_id="merge-1",
        snapshot_id="snap-m1",
        parent_id="node-1",
        attempt_id="attempt-m1",
        status="archived",
        node_class="archived",
        variant_kind="MERGE",
        score=0.5,
        net_gain=0.0,
        cumulative_gain=1.0,
        bounded_regression=0.0,
        created_step=4,
    )
    prune_node = DarwinXNode(
        node_id="node-4",
        snapshot_id="snap-4",
        parent_id="node-1",
        attempt_id="attempt-4",
        status="completed",
        node_class="neutral",
        variant_kind="PRUNE",
        score=0.5,
        net_gain=0.0,
        cumulative_gain=1.0,
        bounded_regression=0.0,
        created_step=5,
    )
    restored.add_node(archived_merge)
    restored.add_node(prune_node)
    assert "merge-1" not in {n.node_id for n in restored.eligible_population()}
    assert restored.consecutive_additive_count("node-4") == 0

    # Claim tasks prioritizes partial/failed tasks, respects active_claims, and returns empty if all solved
    claimed, _cluster = restored.claim_tasks(
        parent=spec_a,
        all_train_tasks=("t-1", "t-2", "t-3", "t-4"),
        n_tasks=1,
        step_key="step=6",
        active_claims={"t-3"},
    )
    assert claimed == ["t-4"]
    all_solved = DarwinXNode(
        node_id="solved-all",
        snapshot_id="snap-all",
        parent_id="root",
        attempt_id="attempt-all",
        status="completed",
        node_class="improver",
        variant_kind="ADDITIVE",
        score=1.0,
        net_gain=1.0,
        cumulative_gain=1.0,
        bounded_regression=0.0,
        solved_tasks=["t-1", "t-2"],
        task_rates={"t-1": 1.0, "t-2": 1.0},
    )
    empty_claim, _ = restored.claim_tasks(
        parent=all_solved,
        all_train_tasks=("t-1", "t-2"),
        n_tasks=1,
        step_key="step=7",
        active_claims=set(),
    )
    assert empty_claim == []

    # Guard canaries exclude claimed tasks and stay within passing tasks
    canaries = restored.pick_guard_canaries(
        passing_tasks=["t-1", "t-2"],
        claimed_tasks=["t-3"],
        guard_count=1,
        step_key="step=6",
    )
    assert len(canaries) == 1 and canaries[0] in ("t-1", "t-2")

    # Collective knowledge puts promoted lessons in What Worked and others in Regressions/Rejections
    restored.record_lesson(
        node_id="node-1",
        kind="promoted",
        surface="skill",
        variant_kind="ADDITIVE",
        rationale="good",
        lesson="Verification skill boosted accuracy.",
        next_directive="Keep extending.",
        improved=["t-2"],
        regressed=[],
        max_entries=10,
    )
    restored.record_lesson(
        node_id="node-2",
        kind="archived",
        surface="skill",
        variant_kind="ADDITIVE",
        rationale="mixed",
        lesson="Specialist B regressed guard.",
        next_directive="Merge later.",
        improved=["t-3"],
        regressed=["t-1"],
        max_entries=10,
    )
    kg = restored.render_collective_knowledge()
    assert "### What Worked Across Population" in kg
    assert "Verification skill boosted accuracy." in kg.split("### Regressions, Rejections & Anti-Patterns")[0]
    assert "Specialist B regressed guard." in kg.split("### Regressions, Rejections & Anti-Patterns")[1]


def test_scalar_verdict_margin_risk_downgrade_qd_gate_and_confirm_plan():
    cfg = normalize_config({"regression_tolerance": 0.0, "regression_margin": 0.05, "guard_strict": False})
    deltas = summarize_task_deltas({"t-1": 1.0, "t-2": 0.0}, {"t-1": 0.97, "t-2": 1.0}, ["t-1", "t-2"])
    # 0.03 drop <= 0.05 margin under guard_strict=False -> PROMOTE
    res_loose = _scalar_verdict(
        variant_kind="ADDITIVE",
        deltas_info=deltas,
        guard_tasks=["t-1"],
        claimed_tasks=["t-2"],
        parent_rates={"t-1": 1.0, "t-2": 0.0},
        candidate_rates={"t-1": 0.97, "t-2": 1.0},
        before_complexity=HarnessComplexity(),
        after_complexity=HarnessComplexity(),
        diff_text="",
        config=cfg,
    )
    assert res_loose["decision"] == "PROMOTE"

    # Under guard_strict=True, 0.03 drop fails preservation -> ARCHIVE (since t-2 was cracked)
    cfg_strict = normalize_config({"regression_tolerance": 0.0, "regression_margin": 0.05, "guard_strict": True})
    res_strict = _scalar_verdict(
        variant_kind="ADDITIVE",
        deltas_info=deltas,
        guard_tasks=["t-1"],
        claimed_tasks=["t-2"],
        parent_rates={"t-1": 1.0, "t-2": 0.0},
        candidate_rates={"t-1": 0.97, "t-2": 1.0},
        before_complexity=HarnessComplexity(),
        after_complexity=HarnessComplexity(),
        diff_text="",
        config=cfg_strict,
    )
    assert res_strict["decision"] == "ARCHIVE"

    # Risk-class downgrade demotes unrouted code/mixed PROMOTE with regressions to ARCHIVE
    dec, reason = _risk_class_downgrade("PROMOTE", surface="code", routed_code=False, regressed_tasks=["t-1"])
    assert dec == "ARCHIVE" and reason is not None
    dec_routed, reason_routed = _risk_class_downgrade(
        "PROMOTE", surface="code", routed_code=True, regressed_tasks=["t-1"]
    )
    assert dec_routed == "PROMOTE" and reason_routed is None

    # QD archive rejects candidates with zero newly cracked tasks when archive_all=False
    no_gain_deltas = summarize_task_deltas({"t-1": 1.0, "t-2": 0.0}, {"t-1": 0.0, "t-2": 0.0}, ["t-1", "t-2"])
    assert (
        _can_qd_archive(
            config=cfg,
            variant_kind="ADDITIVE",
            deltas_info=no_gain_deltas,
            parent_rates={"t-1": 1.0, "t-2": 0.0},
            candidate_rates={"t-1": 0.0, "t-2": 0.0},
            claimed_tasks=["t-2"],
        )
        is False
    )

    # Confirm plan respects confirm_before_parent=False (skips repeat confirm when panel already covered, or k=1)
    cfg_no_confirm = normalize_config(
        {"confirm_before_parent": False, "confirm_k_samples": 3, "fixed_eval_panel": True, "defer_node_full_eval": True}
    )
    assert _confirm_plan(cfg_no_confirm, eval_panel=("t-1", "t-2"), mini_task_rates={"t-1": 1.0, "t-2": 1.0}) == (
        False,
        0,
    )
    assert _confirm_plan(cfg_no_confirm, eval_panel=("t-1", "t-2", "t-3"), mini_task_rates={"t-1": 1.0}) == (True, 1)
    cfg_confirm = normalize_config({"confirm_before_parent": True, "confirm_k_samples": 3})
    assert _confirm_plan(cfg_confirm, eval_panel=("t-1", "t-2"), mini_task_rates={"t-1": 1.0, "t-2": 1.0}) == (True, 3)


def test_task_delta_summary():
    info = summarize_task_deltas(
        {"t-1": 1.0, "t-2": 0.0, "t-3": 0.5},
        {"t-1": 1.0, "t-2": 1.0, "t-3": 0.25},
        ["t-1", "t-2", "t-3"],
        pass_threshold=1.0,
    )
    assert info["net_gain"] == pytest.approx(0.75)
    assert info["bounded_regression"] == pytest.approx(0.25)
    assert info["improved_tasks"] == ["t-2"]
    assert info["regressed_tasks"] == ["t-3"]
    assert info["solved_tasks"] == ["t-1", "t-2"]


# ── Split Operators (analyzer / verdict / parent_select / merge_plan) ──────


def test_darwinx_split_operators_modes_and_json_retry():
    analyzer = DarwinXAnalyzer(max_evidence_chars=4000, max_attempts=3)
    verdict_judge = DarwinXVerdictJudge(max_attempts=3)
    selector = DarwinXComplementarySelector(max_attempts=3)
    merge_planner = DarwinXMergePlanner(max_evidence_chars=4000, max_attempts=3)
    parent = SimpleNamespace(snapshot_id="snap-0", files={"prompts/system.md": b"Base prompt."})
    recorded = []

    # 1. Verdict retries on invalid enum as well as invalid JSON
    verdict_json = json.dumps(
        {
            "decision": "ACCEPT",
            "confidence": 0.9,
            "rationale": "ok",
            "lesson": "works",
            "next_directive": "confirm",
        }
    )
    replies = iter(["not json", json.dumps({"decision": "INVALID_ENUM"}), verdict_json])
    ctx = SimpleNamespace(
        config={},
        llm=SimpleNamespace(ask=lambda _prompt: next(replies)),
        record=lambda name, payload: recorded.append((name, payload)),
    )
    report = verdict_judge.run(
        {
            "parent": parent,
            "variant_kind": "ADDITIVE",
            "surface": "skill",
            "k_samples": 3,
            "net_gain": 1.0,
            "bounded_regression": 0.0,
            "regression_tolerance": 0.0,
            "task_deltas_block": "- t-2: 0.0 -> 1.0",
            "diff_summary": "+verify output",
            "analysis_summary": "Add verification rule",
            "proposer_max_attempts": 3,
        },
        ctx,
    )
    parsed = json.loads(report.plan)
    assert parsed["available"] is True
    assert parsed["decision"] == "PROMOTE"
    assert parsed["lesson"] == "works"

    # 2. llm_first parent_select retries on unknown node_id until valid card node_id returned
    ps_replies = iter([json.dumps({"node_id": "nonexistent"}), json.dumps({"node_id": "node-1", "rationale": "best"})])
    ps_ctx = SimpleNamespace(
        config={},
        state=None,
        llm=SimpleNamespace(ask=lambda _prompt: next(ps_replies)),
        record=lambda name, payload: recorded.append((name, payload)),
    )
    ps_sel = selector.run(
        {
            "mode": "llm_first",
            "step_idx": 2,
            "archive_cards": ({"node_id": "root"}, {"node_id": "node-1"}),
            "proposer_max_attempts": 2,
        },
        ps_ctx,
    )
    assert ps_sel.parent_id == "node-1"

    # 3. analyze embeds preserve_extend_block into DiagnosisReport.summary & passes lineage_diff_block for PRUNE
    seen_prompts: list[str] = []
    an_ctx = SimpleNamespace(
        config={},
        llm=SimpleNamespace(
            ask=lambda prompt: (seen_prompts.append(prompt), "Concrete plan: add verification step.")[1]
        ),
        record=lambda name, payload: recorded.append((name, payload)),
    )
    an_report = analyzer.run(
        DiagnoseInput(
            parent=parent,
            stage_notes={
                "variant_kind": "ADDITIVE",
                "preserve_extend_block": "## Preserve-and-Extend Contract\nPRESERVE t-1",
                "routed_code_block": "## Routed-Code Contract",
                "claimed_tasks": ("t-2",),
            },
        ),
        an_ctx,
    )
    assert "Preserve-and-Extend Contract" in an_report.summary
    assert "Routed-Code Contract" in an_report.summary

    prune_ctx = SimpleNamespace(
        config={},
        llm=SimpleNamespace(ask=lambda prompt: (seen_prompts.append(prompt), "Prune dead branch.")[1]),
        record=lambda name, payload: recorded.append((name, payload)),
    )
    analyzer.run(
        DiagnoseInput(
            parent=parent,
            stage_notes={
                "variant_kind": "PRUNE",
                "lineage_diff_block": "## Accumulated Diff Since Root\n+dead rule",
            },
        ),
        prune_ctx,
    )
    assert "Accumulated Diff Since Root" in seen_prompts[-1]

    # 4. merge_plan uses MERGE_PLAN prompt and empty analyze raises ValueError after retries
    mp_ctx = SimpleNamespace(
        config={},
        state=None,
        llm=SimpleNamespace(ask=lambda _prompt: "Merge secondary skill cleanly."),
        record=lambda name, payload: recorded.append((name, payload)),
    )
    mp_task = merge_planner.run(
        {
            "mode": "merge_plan",
            "parent": parent,
            "primary_id": "node-1",
            "merge_contract_block": "## Preserve-and-Extend Contract (recombination)",
        },
        mp_ctx,
    )
    assert "Merge secondary skill cleanly." in mp_task.instruction

    empty_ctx = SimpleNamespace(
        config={},
        llm=SimpleNamespace(ask=lambda _prompt: "   "),
        record=lambda name, payload: recorded.append((name, payload)),
    )
    with pytest.raises(ValueError, match="empty plan"):
        analyzer.run(DiagnoseInput(parent=parent, stage_notes={"proposer_max_attempts": 2}), empty_ctx)


# ── Built-in Registration, Policy Compilation & Example Experiment ──────────


def test_darwinx_policy_and_searchqa_example_compile(tmp_path):
    overlay = method_recipe("darwinx")
    assert overlay["orchestrator"]["use"] == "darwinx"

    declarations = {"prompt": ["prompts/system.md"], "skill": ["skills/**"], "code": ["runtime/**"]}
    profile_code_no_gw = {
        "target": {"runtime": {"trusted_model_gateway": False}},
        "orchestrator": {"use": "darwinx", "operators": {}},
        "scope": {
            "editable": ["code"],
            "readonly": [],
            "modules": {"core": ["runtime/agent.py"]},
        },
        "loop": {"max_attempts": 6},
    }
    with pytest.raises(ValueError, match="trusted_model_gateway"):
        compile_policy(profile_code_no_gw, [], declarations)

    profile_code_with_gw = dict(profile_code_no_gw, target={"runtime": {"trusted_model_gateway": True}})
    scope, _ = compile_policy(profile_code_with_gw, [], declarations)
    assert scope["editable"] == ["runtime/agent.py"]

    # Out-of-bounds scope.modules must be rejected by compile_policy
    profile_oob_modules = {
        "target": {"runtime": {"trusted_model_gateway": True}},
        "orchestrator": {"use": "darwinx", "operators": {}},
        "scope": {
            "editable": ["prompt"],
            "readonly": [],
            "modules": {"bad": ["outside/secret.py"]},
        },
        "loop": {"max_attempts": 6},
    }
    with pytest.raises(ValueError):
        compile_policy(profile_oob_modules, [], declarations)

    # Native method completion check
    assert completed({"selected_version": "snap-1", "reason": "total_steps"}, {"method": "darwinx"}) is True

    # SearchQA DarwinX config loads and validates cleanly with aligned max_attempts
    example_path = tmp_path / "liteagent-searchqa-darwinx.yaml"
    example_path.write_text(
        yaml.safe_dump(
            {
                "name": "searchqa-darwinx",
                "target": {"kind": "agent", "backend": "liteagent", "runtime": {"trusted_model_gateway": True}},
                "scope": {
                    "editable": ["prompt", "code"],
                    "readonly": [],
                    "modules": {"instruction": ["prompts/system.md"], "core": ["runtime/agent.py"]},
                },
                "orchestrator": {"preset": "darwinx"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
                "loop": {
                    "max_attempts": 13,
                    "scheduling": {"quotas": {"search": {"frontier": 2}, "compute": {"slots": 1}}},
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    loaded = load_experiment(example_path)
    cfg_doc = loaded.get("config", loaded)
    assert cfg_doc["orchestrator"]["use"] == "darwinx"
    assert cfg_doc["loop"]["max_attempts"] == 13
    assert cfg_doc["loop"]["scheduling"]["quotas"]["search"]["frontier"] >= 2


# ── Scope Rejection, Checkpoint Integration & README Contract ───────────────


def test_darwinx_scope_rejects_unauthorized_write_via_candidate_workspace(tmp_path):
    from corsi.contracts.models import DiagnosisReport, FileState, OperatorContext, ScopeSpec
    from corsi.orchestration.operator.optimize.direct_llm_patch import DirectLLMPatch
    from corsi.substrate.storage.scope_guard import ScopeGuard
    from corsi.substrate.storage.snapshot_store import FileRules, ScopeViolation, SnapshotStore, build_snapshot

    store = SnapshotStore(tmp_path / "run", FileRules(lambda _: True, "darwinx-scope"), run_id="run-scope")
    root = store.save(
        build_snapshot(
            {
                "prompts/system.md": FileState(b"Base prompt.\n"),
                "skills/core/SKILL.md": FileState(b"# Core\n"),
                "runtime/agent.py": FileState(b"def solve(): return 1\n"),
                "secret/answers.json": FileState(b'{"a": 1}\n'),
            }
        )
    )
    scope = ScopeGuard(
        ScopeSpec(
            editable_globs=("prompts/**", "skills/**"),
            readonly_globs=("runtime/**",),
            no_access_globs=("secret/**",),
        )
    )
    diagnosis = DiagnosisReport(parent_snapshot_id=root.snapshot_id, summary="Edit harness", plan="Edit harness")

    def _model_returning(ops):
        class _Model:
            @staticmethod
            async def invoke(**kwargs):
                return SimpleNamespace(content=json.dumps({"operations": ops}), finish_reason="stop")

        return _Model()

    # 1. Writing to readonly path must be rejected by CandidateWorkspace / ScopeGuard.
    with store.edit(root, scope) as candidate:
        records = {}
        with pytest.raises(ScopeViolation, match="readonly"):
            DirectLLMPatch("Improve harness").optimize(
                candidate,
                diagnosis,
                OperatorContext(
                    call_id="c-ro",
                    llm=_model_returning([{"op": "write", "path": "runtime/agent.py", "content": "hacked"}]),
                    record=records.__setitem__,
                ),
            )
        assert candidate.read_bytes("runtime/agent.py") == b"def solve(): return 1\n"

    # 2. Writing to no_access path must also be rejected and remain hidden.
    with store.edit(root, scope) as candidate:
        records = {}
        with pytest.raises(ScopeViolation, match="no_access"):
            DirectLLMPatch("Improve harness").optimize(
                candidate,
                diagnosis,
                OperatorContext(
                    call_id="c-noaccess",
                    llm=_model_returning([{"op": "write", "path": "secret/answers.json", "content": "{}"}]),
                    record=records.__setitem__,
                ),
            )

    # 3. Writing inside editable skills/** succeeds cleanly without touching protected paths.
    with store.edit(root, scope) as candidate:
        records = {}
        DirectLLMPatch("Improve harness").optimize(
            candidate,
            diagnosis,
            OperatorContext(
                call_id="c-ok",
                llm=_model_returning([{"op": "write", "path": "skills/verify/SKILL.md", "content": "# Verify\n"}]),
                record=records.__setitem__,
            ),
        )
        created = store.create_candidate(root, candidate)
    assert created.snapshot.files["skills/verify/SKILL.md"].content == b"# Verify\n"
    assert created.snapshot.files["runtime/agent.py"] == root.files["runtime/agent.py"]
    assert created.snapshot.files["secret/answers.json"] == root.files["secret/answers.json"]


def test_darwinx_readme_parameter_table_matches_config():
    import re

    readme_text = (PROJECT / "corsi/algorithm/darwinx/README.md").read_text(encoding="utf-8")
    section = readme_text.split("### 关键配置参数", 1)[1].split("## ", 1)[0]
    documented: set[str] = set()
    for line in section.splitlines():
        if line.startswith("| `"):
            first_col = line.split("|")[1]
            documented.update(re.findall(r"`([a-z0-9_]+)`", first_col))
    actual = set(normalize_config({}).keys()) - {"seed"}
    assert documented == actual, f"missing={actual - documented}, extra={documented - actual}"
    assert "`loop.run_seed`" in section
