# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for full SkillAdam: config, diff engine, MomentumTracker, Stage 0, prompts, and recipe."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.skilladam import orchestrator as skilladam_orch
from corsi.algorithm.skilladam.config import normalize_config, prepare
from corsi.algorithm.skilladam.momentum import MomentumTracker
from corsi.algorithm.skilladam.operators.diagnose.memory import IssueTracker
from corsi.algorithm.skilladam.patch import PatchApplyError, apply, apply_with_report, diagnose_patch_failure
from corsi.algorithm.skilladam.policy import budget, verdict
from corsi.algorithm.skilladam.prompt_templates import (
    build_budget_section,
    build_iteration_messages,
    build_momentum_messages,
    build_stage0_messages,
    parse_iteration_generation,
)
from corsi.algorithm.skilladam.stage0 import Stage0SkillDraft, Stage0ValidationError, Stage0WordLimitError
from corsi.algorithm.skilladam.trajectory import condense_train_trajectories
from corsi.application.experiment import plan_experiment
from corsi.contracts.models import DiagnoseInput, OperatorContext, ScopeView
from corsi.substrate.configuration import ConfigurationError
from tests.support.paths import PROJECT
from tests.support.worker_receipts import ReceiptModel


def _report(values, em, f1):
    return dict(
        conditions={
            "tasks": ["a", "b"],
            "metrics": {"correct": {"direction": "maximize"}, "f1": {"direction": "maximize"}},
        },
        items=[dict(task_id=task, repetition=0, scores={"correct": value}) for task, value in values],
        metrics={"correct": em, "f1": f1},
    )


def test_paired_variance_counts_rejected_edits_and_aligns_task_identity():
    config = normalize_config({})
    before = _report([("a", 0), ("b", 1)], 0.5, 0.5)
    after = _report([("b", 0), ("a", 1)], 0.5, 0.5)
    accepted, updated, _ = verdict(before, after, 0.0, config)
    assert not accepted
    assert updated == pytest.approx(0.2)
    assert budget(updated, config) == 1
    assert budget(0, config) == 4


@pytest.mark.parametrize(
    ("em", "f1", "accepted"),
    [
        (0.54, 0.45, False),
        (0.46, 0.525, False),
        (0.54, 0.451, True),
        (0.461, 0.525, True),
    ],
)
def test_paper_gate_boundaries(em, f1, accepted):
    before = _report([("a", 0), ("b", 1)], 0.5, 0.5)
    after = _report([("a", 0), ("b", 1)], em, f1)
    assert verdict(before, after, 0.0, normalize_config({}))[0] is accepted


def test_custom_metric_and_gate():
    config = normalize_config(
        {
            "variance_metric": "success_rate",
            "gate": {"success_rate": {"min_gain": 0.1, "max_drop": 0.05}},
        }
    )
    before = dict(
        conditions={"metrics": {"success_rate": {"direction": "maximize"}}},
        items=[dict(task_id="a", repetition=0, scores={"success_rate": 0.5})],
        metrics={"success_rate": 0.5},
    )
    after = dict(
        before,
        items=[dict(task_id="a", repetition=0, scores={"success_rate": 0.7})],
        metrics={"success_rate": 0.7},
    )
    accepted, _, gains = verdict(before, after, 0, config)
    assert accepted and gains["success_rate"] == pytest.approx(0.2)
    with pytest.raises(ConfigurationError, match="requires benchmark metrics"):
        verdict(before, after, 0, normalize_config({}))


def test_config_modes_and_incompatible_operator_rejection():
    cfg = normalize_config({"validation_mode": "disjoint", "batch_size": 4, "validation_batch_size": 3})
    assert cfg["validation_mode"] == "disjoint"
    assert cfg["validation_batch_size"] == 3

    with pytest.raises(ConfigurationError, match="same_batch"):
        normalize_config({"validation_mode": "same_batch", "batch_size": 4, "validation_batch_size": 2})
    with pytest.raises(ConfigurationError, match="sampling_strategy"):
        normalize_config({"sampling_strategy": "unsupported"})

    operators = {
        "diagnose": {"module": "corsi.algorithm.skilladam.operators.diagnose.memory", "name": "IssueTracker"},
        "optimize": {"module": "library.common.operators.optimize.direct_llm_patch", "name": "DirectLLMPatch"},
    }
    with pytest.raises(ConfigurationError, match="SkillAdam requires SkillProposal"):
        prepare({}, tasks=[], evaluation_options={}, operators=operators)

    short_ops = {"diagnose": {"use": "skilladam_memory"}, "optimize": {"use": "skilladam_proposal"}}
    tasks = [SimpleNamespace(split="train") for _ in range(7)] + [SimpleNamespace(split="val")]
    opts, identity, _ = prepare(
        {"validation_mode": "disjoint", "batch_size": 4, "validation_batch_size": 3},
        tasks=tasks,
        evaluation_options={"repetitions": 1},
        operators=short_ops,
    )
    assert opts["validation_mode"] == "disjoint"
    assert "seed" not in identity


def test_patch_context_matching_dash_recovery_intent_fallback_and_diagnostics():
    path = "skills/example/SKILL.md"
    # Inaccurate @@ line numbers still locate correctly by context lines!
    patch_inaccurate_ln = (
        "--- a/SKILL.md\n+++ b/SKILL.md\n"
        "@@ -99,2 +99,2 @@\n"
        " keep\n"
        "-end\n"
        "+done\n"
    )
    assert apply("old\nkeep\nend\n", patch_inaccurate_ln, path, 2) == "old\nkeep\ndone\n"

    # Markdown list dash ambiguity recovery ("- check" vs "check")
    original_md = "## Error Avoidance\n- Check units carefully.\n- Verify dates.\n"
    dash_patch = "--- a/SKILL.md\n+++ b/SKILL.md\n@@ -1,3 +1,3 @@\n ## Error Avoidance\n- Check units carefully.\n+ - Check all numeric units.\n  Verify dates.\n"
    updated_md = apply(original_md, dash_patch, path, 2)
    assert "Check all numeric units." in updated_md

    # Tier 3 intent fallback: pure-add hunk with a hallucinated context line still anchors on real context!
    intent_patch = (
        f"--- a/{path}\n+++ b/{path}\n"
        "@@ -1,3 +1,4 @@\n"
        " ## Error Avoidance\n"
        " hallucinated line not in file\n"
        "+- Never guess missing facts.\n"
    )
    report = apply_with_report(original_md, intent_patch, path, 2, fallback=True)
    assert report.mode == "fallback"
    assert report.hunks_intent == 1
    assert "- Never guess missing facts." in report.text

    # Strict budget and wrong-file rejection
    two_hunk = (
        f"--- a/{path}\n+++ b/{path}\n"
        "@@ -1 +1 @@\n-old\n+new\n"
        "@@ -3 +3 @@\n-end\n+done\n"
    )
    assert apply("old\nkeep\nend\n", two_hunk, path, 2) == "new\nkeep\ndone\n"
    with pytest.raises(PatchApplyError, match="[Oo]ver-budget"):
        apply("old\nkeep\nend\n", two_hunk, path, 1)
    with pytest.raises(PatchApplyError, match="selected skill"):
        apply("old\nkeep\nend\n", two_hunk, "skills/other/SKILL.md", 2)

    # Per-hunk diagnostics highlight mismatches
    bad_hunk = f"--- a/{path}\n+++ b/{path}\n@@ -1,2 +1,2 @@\n ## Error Avoidance\n-nonexistent line\n+replacement\n"
    diag = diagnose_patch_failure(original_md, bad_hunk, selected_path=path)
    assert "FAILED" in diag
    assert "nonexistent line" in diag


def test_momentum_tracker_six_actions_disobedience_and_roundtrip():
    tracker = MomentumTracker()
    tracker.set_iteration(0)
    tracker.apply_action(
        {
            "action": "report_problem",
            "label": "context-ignored",
            "description": "Agent ignores supplied context facts.",
            "evidence": "Trajectory [1]",
            "failure_type": "rule_missing",
            "inherited_from_iteration": True,
        }
    )
    tracker.apply_action(
        {
            "action": "record_attempt",
            "label": "context-ignored",
            "approach": "Add context verification step.",
            "problem_addressed": True,
        }
    )
    tracker.fill_gate_result(True)

    tracker.set_iteration(1)
    tracker.apply_action(
        {
            "action": "report_disobedience",
            "label": "context-ignored",
            "violations": ["Trajectory [2]: skipped context check"],
        }
    )
    tracker.apply_action(
        {
            "action": "set_examples_state",
            "label": "context-ignored",
            "examples_present": False,
            "evidence": "No concrete example pair under step 2.",
        }
    )

    rendered = tracker.render_memory()
    assert "context-ignored" in rendered
    assert "[addressed=yes, gate=accepted]" in rendered
    assert "disobedience (iter_1)" in rendered
    assert "NO concrete examples attached yet" in rendered

    restored = MomentumTracker.from_dict(tracker.to_dict())
    assert restored.to_dict() == tracker.to_dict()

    # Resolve & reopen flow
    restored.set_iteration(2)
    restored.apply_action({"action": "resolve_problem", "label": "context-ignored", "evidence": "Passed [3]"})
    assert restored.problems["context-ignored"].status == "resolved"
    restored.apply_action({"action": "reopen_problem", "label": "context-ignored", "evidence": "Failed [4]"})
    assert restored.problems["context-ignored"].status == "open"


def test_stage0_validation_word_limit_leakage_and_rendering():
    good_raw = json.dumps(
        {
            "metadata_json": {
                "name": "answering-searchqa-questions",
                "description": "Extracts verified short answers from context passages. Use when answering factual QA queries.",
                "when_to_use": [
                    "The user asks a factual question accompanied by reference snippets",
                    "A concise exact-match answer must be verified against supplied context",
                ],
            },
            "skill_body_md": "## Workflow\n1. Read context carefully.\n\n## Error Avoidance\n- Never guess unseen facts.",
        }
    )
    draft = Stage0SkillDraft.from_raw_text(good_raw, max_words=100)
    rendered = draft.render_skill_md()
    assert rendered.startswith("---\nname: answering-searchqa-questions\n")
    assert "## Workflow" in rendered and "## Error Avoidance" in rendered

    # Word limit error
    long_raw = json.dumps(
        {
            "metadata_json": {
                "name": "long-skill",
                "description": "Handles QA tasks cleanly.",
                "when_to_use": ["Condition A", "Condition B"],
            },
            "skill_body_md": "## Workflow\n" + " ".join(["word"] * 40) + "\n\n## Error Avoidance\n- Check.",
        }
    )
    with pytest.raises(Stage0WordLimitError):
        Stage0SkillDraft.from_raw_text(long_raw, max_words=20)

    # Leakage rejection
    leak_raw = good_raw.replace("Never guess unseen facts.", "Fix case_42 directly.")
    with pytest.raises(Stage0ValidationError, match="leakage"):
        Stage0SkillDraft.from_raw_text(leak_raw)


def test_trajectory_condenser_and_prompt_parsers():
    report = {
        "split": "train",
        "items": [
            {
                "task_id": "train-0",
                "status": "graded",
                "scores": {"correct": 0.0, "f1": 0.2},
                "calls": [
                    {
                        "stage": "execute",
                        "status": "ok",
                        "result": {"output": {"task_prompt": "What is X?", "answer": "wrong"}},
                    }
                ],
            }
        ],
    }
    trajs = condense_train_trajectories(report, {"train-0": {"question": "What is X?"}})
    assert len(trajs) == 1
    assert "## Query" in trajs[0]["markdown"]
    assert "failure (correct=0.0, f1=0.2)" in trajs[0]["markdown"]

    assert "at most **3 edits**" in build_budget_section(3)
    assert build_stage0_messages(trajectories=trajs, vendor_prompt="Base", metric_interpretation="EM")[0]["role"] == "system"
    iter_msgs = build_iteration_messages(
        current_skill="## Workflow\n1. Read.",
        skill_path="skills/s/SKILL.md",
        trajectories=trajs,
        momentum_memory_md="No problems tracked yet.",
        vendor_prompt="Base",
        metric_interpretation="EM",
        edit_budget=2,
    )
    assert "at most **2 edits**" in iter_msgs[1]["content"]
    assert build_momentum_messages(
        current_skill="## Workflow",
        tracker_state_text="",
        trajectories=trajs,
        proposed_patch="",
        proposal_reasoning="",
        accepted=False,
        gains={},
        vendor_prompt="Base",
        metric_interpretation="EM",
    )

    reasoning, diff = parse_iteration_generation('{"reasoning": "Fix step 1", "patch": "--- a/SKILL.md\\n+++ b/SKILL.md"}')
    assert reasoning == "Fix step 1" and "--- a/SKILL.md" in diff
    raw_r, raw_d = parse_iteration_generation("--- a/SKILL.md\n+++ b/SKILL.md\n@@ -1 +1 @@\n-a\n+b")
    assert raw_r and "+b" in raw_d


@pytest.mark.parametrize(
    ("reply", "updated", "error"),
    [
        ('[{"action":"resolve_problem","label":"context","evidence":"ok"}]', True, None),
        ('```json\n[{"label":"context","status":"resolved"}]\n```', True, None),
        ('```\r\n[{"label":"context","status":"resolved"}]\r\n```', True, None),
        ("[]", False, None),
        ('{"label":"context"}', False, "Expected a JSON array"),
        ("not JSON", False, "Expecting value"),
    ],
)
def test_issue_tracker_records_actions_and_malformed_replies(reply, updated, error):
    artifacts = {}
    ctx = OperatorContext(
        call_id="memory",
        llm=ReceiptModel(reply),
        record=artifacts.__setitem__,
    )
    req = DiagnoseInput(
        parent=ScopeView("parent", {}),
        rollout={"items": []},
        stage_notes={"memory": {"existing": {"status": "open"}}},
    )
    report = IssueTracker().run(req, ctx)
    tracker = MomentumTracker.from_dict(json.loads(report.summary))
    assert "existing" in tracker.problems
    if updated:
        assert tracker.problems["context"].status == "resolved"
    else:
        assert "context" not in tracker.problems
    assert artifacts["skilladam-memory-response"]["content"] == reply
    failure = artifacts.get("skilladam-memory-parse-error")
    if error:
        assert error in failure["reason"]
    else:
        assert failure is None


def test_recipe_and_searchqa_experiment_config_load(tmp_path):
    assert getattr(skilladam_orch, "RETIRES_ORCHESTRATOR_SEED", False) is True

    recipe_path = PROJECT / "corsi/algorithm/skilladam/recipe.yaml"
    raw = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
    assert raw["scope_limit"] == {"editable": ["skill"], "readonly": "any"}
    assert raw["orchestrator"]["use"] == "skilladam"
    assert "seed" not in raw["orchestrator"]["config"]

    example = PROJECT / "examples/searchqa/variants/liteagent-searchqa-skilladam.yaml"
    planned = plan_experiment(example, tmp_path / "skilladam-plan")
    assert planned["recipe"]["orchestrator"]["use"] == "skilladam"
    assert planned["recipe"]["loop"]["run_seed"] == 42


def test_review_regressions_atomic_patch_anchor_stage0_name_and_namespace():
    path = "skills/main/SKILL.md"
    # 1. Partial multi-hunk failure must raise and avoid returning partial edits.
    partial_patch = (
        f"--- a/{path}\n+++ b/{path}\n"
        "@@ -1,2 +1,2 @@\n-old\n+new\n keep\n"
        "@@ -3,2 +3,2 @@\n-missing_line\n+changed\n"
    )
    with pytest.raises(PatchApplyError, match="Hunk 2"):
        apply_with_report("old\nkeep\nend\n", partial_patch, path, 3, fallback=True)

    # 2. Tier-3 pure-add skips blank context lines so insertion stays in ## Workflow.
    doc = "## Workflow\n1. Step one.\n\n## Error Avoidance\n- Rule A.\n\n"
    add_patch = (
        f"--- a/{path}\n+++ b/{path}\n"
        "@@ -1,4 +1,5 @@\n"
        " ## Workflow\n"
        " hallucinated line\n"
        " \n"
        "+2. Step two.\n"
    )
    res = apply_with_report(doc, add_patch, path, 2, fallback=True)
    assert res.text.index("2. Step two.") < res.text.index("## Error Avoidance")

    # 3. Stage 0 aligns rendered frontmatter name with directory name.
    raw = json.dumps(
        {
            "metadata_json": {
                "name": "solving-searchqa",
                "description": "Concise QA skill.",
                "when_to_use": ["Condition A", "Condition B"],
            },
            "skill_body_md": "## Workflow\n1. Check.\n\n## Error Avoidance\n- Avoid guesses.",
        }
    )
    draft = Stage0SkillDraft.from_raw_text(raw)
    assert draft.render_skill_md(skill_name="main").startswith("---\nname: main\n")

    # 4. prepare() returns single-key namespace without long prompt blobs.
    short_ops = {"diagnose": {"use": "skilladam_memory"}, "optimize": {"use": "skilladam_proposal"}}
    tasks = [SimpleNamespace(split="train") for _ in range(15)] + [SimpleNamespace(split="val")]
    _, identity, _ = prepare({}, tasks=tasks, evaluation_options={"repetitions": 1}, operators=short_ops)
    assert list(identity) == ["skilladam"]
    assert "vendor_prompt" not in identity["skilladam"]
    assert "seed" not in identity["skilladam"]
