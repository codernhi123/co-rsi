# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for AutoSaddler config, EvoDAG policies, static verification, operators, and example YAML."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.autosaddler.config import normalize_config, prepare
from corsi.algorithm.autosaddler.evodag import (
    all_cases_passing,
    build_history_summary,
    compare_matched_valid,
    component_source_options,
    create_initial_state,
    resolve_patch_phase,
    select_best_candidate,
    select_minibatch,
    verify_candidate_patch,
)
from corsi.algorithm.autosaddler.operators.diagnose import (
    AutoSaddlerDiagnoser,
    AutoSaddlerEvolver,
    AutoSaddlerReflector,
)
from corsi.algorithm.autosaddler.operators.optimize.autosaddler_editor import AutoSaddlerEditor
from corsi.application.experiment import plan_experiment
from corsi.contracts.models import DiagnoseInput, DiagnosisReport, ScopeView
from corsi.kernel.recipe import normalize_recipe
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


def _eval_report(items: list[dict], *, metric: str = "score") -> dict:
    return {
        "split": "train",
        "complete": True,
        "conditions": {"metrics": {metric: {"direction": "maximize"}}},
        "items": items,
    }


def test_normalize_config_defaults_and_rejections():
    cfg = normalize_config({})
    assert cfg["max_iterations"] == 6
    assert cfg["task_selection"] == "epoch_shuffled"
    assert cfg["batch_size"] == 3
    assert cfg["capability_phase_epochs"] == 1
    assert cfg["development_policy"] == "full_on_accept"
    assert cfg["anti_cheating"] is True
    assert cfg["seed"] is None

    with pytest.raises(ValueError, match="max_iterations"):
        normalize_config({"max_iterations": 0})
    with pytest.raises(ValueError, match="batch_size"):
        normalize_config({"batch_size": 0})
    with pytest.raises(ValueError, match="task_selection"):
        normalize_config({"task_selection": "random"})
    with pytest.raises(ValueError, match="pass_threshold"):
        normalize_config({"pass_threshold": 0.0})
    with pytest.raises(ValueError, match="pass_threshold"):
        normalize_config({"pass_threshold": 1.5})
    with pytest.raises(ValueError, match="steering_forbidden_extensions"):
        normalize_config({"steering_forbidden_extensions": ["py"]})
    with pytest.raises(ValueError, match="enable_reflection"):
        normalize_config({"enable_reflection": "yes"})


def test_prepare_checks_train_and_validation_splits():
    train_task = SimpleNamespace(split="train", task_id="t1")
    val_task = SimpleNamespace(split="val", task_id="v1")

    with pytest.raises(ValueError, match="Train"):
        prepare({}, operators={}, tasks=(val_task,))
    with pytest.raises(ValueError, match="Validation"):
        prepare({"development_policy": "full_on_accept"}, operators={}, tasks=(train_task,))
    cfg_never, identity, scores = prepare({"development_policy": "never"}, operators={}, tasks=(train_task,))
    assert cfg_never["development_policy"] == "never" and "search" in identity and scores is True
    cfg_full, _, _ = prepare({"development_policy": "full_on_accept"}, operators={}, tasks=(train_task, val_task))
    assert cfg_full["development_policy"] == "full_on_accept"


def test_select_minibatch_fixed_and_epoch_shuffled_determinism():
    tasks = ("case-1", "case-2", "case-3", "case-4", "case-5")
    b0, p0 = select_minibatch(tasks, policy="fixed", batch_size=3, seed=42, iteration=0)
    b1, _ = select_minibatch(tasks, policy="fixed", batch_size=3, seed=42, iteration=1)
    assert b0 == ("case-1", "case-2", "case-3")
    assert b1 == ("case-4", "case-5", "case-1")
    assert p0["policy"] == "fixed"

    e0_a, prov_a = select_minibatch(tasks, policy="epoch_shuffled", batch_size=3, seed=42, iteration=0)
    e0_b, prov_b = select_minibatch(tasks, policy="epoch_shuffled", batch_size=3, seed=42, iteration=0)
    e1, _ = select_minibatch(tasks, policy="epoch_shuffled", batch_size=3, seed=42, iteration=1)
    assert e0_a == e0_b
    assert prov_a == prov_b
    assert len(set(e0_a)) == 3
    assert len(set(e1)) == 3
    # First two batches cover all 5 tasks across epoch boundary without duplicating inside a batch
    assert set(e0_a) | set(e1) == set(tasks)


def test_resolve_patch_phase_explicit_and_epoch_derived():
    # Paper formula: k = E * ceil(|D_train| / B) = 1 * ceil(7 / 3) = 3
    assert resolve_patch_phase(0, num_train=7, batch_size=3, capability_phase_iterations=None, capability_phase_epochs=1) == ("capability", 3)
    assert resolve_patch_phase(2, num_train=7, batch_size=3, capability_phase_iterations=None, capability_phase_epochs=1) == ("capability", 3)
    assert resolve_patch_phase(3, num_train=7, batch_size=3, capability_phase_iterations=None, capability_phase_epochs=1) == ("steering", 3)
    assert resolve_patch_phase(0, num_train=7, batch_size=3, capability_phase_iterations=0, capability_phase_epochs=1) == ("steering", 0)
    assert resolve_patch_phase(1, num_train=7, batch_size=3, capability_phase_iterations=2, capability_phase_epochs=1) == ("capability", 2)
    assert resolve_patch_phase(2, num_train=7, batch_size=3, capability_phase_iterations=2, capability_phase_epochs=1) == ("steering", 2)


def test_compare_matched_valid_strict_improvement_and_classification():
    parent = _eval_report(
        [
            {"task_id": "t1", "repetition": 0, "status": "graded", "scores": {"score": 1.0}},
            {"task_id": "t2", "repetition": 0, "status": "graded", "scores": {"score": 0.0}},
            {"task_id": "t3", "repetition": 0, "status": "error", "failure_scored": True, "scores": {"score": 0.0}},
        ]
    )
    child_better = _eval_report(
        [
            {"task_id": "t1", "repetition": 0, "status": "graded", "scores": {"score": 1.0}},
            {"task_id": "t2", "repetition": 0, "status": "graded", "scores": {"score": 1.0}},
            {"task_id": "t3", "repetition": 0, "status": "graded", "scores": {"score": 0.0}},
        ]
    )
    comp = compare_matched_valid(parent, child_better, metric="score", direction="maximize", pass_threshold=1.0)
    # t3 is excluded because parent observation was invalid (failure_scored=True)
    assert comp.compared_case_ids == ("t1", "t2")
    assert comp.before_score == pytest.approx(0.5)
    assert comp.after_score == pytest.approx(1.0)
    assert comp.accepted is True
    assert comp.case_outcomes == {"t1": "still_passing", "t2": "fixed"}

    # Equal score (tie) is declined (strict improvement required)
    child_tie = _eval_report(
        [
            {"task_id": "t1", "repetition": 0, "status": "graded", "scores": {"score": 0.0}},
            {"task_id": "t2", "repetition": 0, "status": "graded", "scores": {"score": 1.0}},
            {"task_id": "t3", "repetition": 0, "status": "graded", "scores": {"score": 1.0}},
        ]
    )
    comp_tie = compare_matched_valid(parent, child_tie, metric="score", direction="maximize", pass_threshold=1.0)
    assert comp_tie.accepted is False
    assert comp_tie.case_outcomes == {"t1": "regressed", "t2": "fixed"}

    assert all_cases_passing(child_better, metric="score", direction="maximize", pass_threshold=1.0) is False
    all_pass_report = _eval_report(
        [
            {"task_id": "t1", "repetition": 0, "status": "graded", "scores": {"score": 1.0}},
            {"task_id": "t2", "repetition": 0, "status": "graded", "scores": {"score": 1.0}},
        ]
    )
    assert all_cases_passing(all_pass_report, metric="score", direction="maximize", pass_threshold=1.0) is True


def test_verify_candidate_patch_checks_syntax_hooks_steering_and_anti_cheat():
    base = {
        "prompts/system.md": b"Base prompt.\n",
        "tools/helper.py": b"def ok():\n    return 1\n",
        "hook.json": b'{"hooks": {"PreToolUse": []}}\n',
    }
    # 1. Empty diff rejected
    res = verify_candidate_patch(base, dict(base), patch_phase="capability", train_case_ids=("case_abc1",))
    assert not res.accepted and res.check == "empty_diff"

    # 2. Python syntax error rejected
    bad_py = {**base, "tools/helper.py": b"def broken(:\n    pass\n"}
    res = verify_candidate_patch(base, bad_py, patch_phase="capability", train_case_ids=("case_abc1",))
    assert not res.accepted and res.check == "python_compile"

    # 3. Invalid hook.json schema rejected
    bad_hook = {**base, "hook.json": b'{"hooks": {"PreToolUse": [{"matcher": "[", "hooks": []}]}}'}
    res = verify_candidate_patch(base, bad_hook, patch_phase="steering", train_case_ids=("case_abc1",))
    assert not res.accepted and res.check == "hook_config"

    # 4. Steering scope rejects .py edits when enforced, allows in capability phase
    py_edit = {**base, "tools/helper.py": b"def ok():\n    return 2\n"}
    res_steer = verify_candidate_patch(
        base,
        py_edit,
        patch_phase="steering",
        train_case_ids=("case_abc1",),
        enforce_steering_scope=True,
    )
    assert not res_steer.accepted and res_steer.check == "steering_scope"
    res_cap = verify_candidate_patch(
        base,
        py_edit,
        patch_phase="capability",
        train_case_ids=("case_abc1",),
        enforce_steering_scope=True,
    )
    assert res_cap.accepted

    # 5. Anti-cheating rejects hardcoded train case IDs (>= 4 chars), ignores short numeric IDs
    cheat_prompt = {**base, "prompts/system.md": b"If case_abc1 then answer 42.\n"}
    res_cheat = verify_candidate_patch(base, cheat_prompt, patch_phase="steering", train_case_ids=("case_abc1", "1"))
    assert not res_cheat.accepted and res_cheat.check == "anti_cheating"

    normal_prompt = {**base, "prompts/system.md": b"Rule 1: Always double-check answers.\n"}
    res_ok = verify_candidate_patch(base, normal_prompt, patch_phase="steering", train_case_ids=("case_abc1", "1"))
    assert res_ok.accepted


def test_evodag_ranking_ties_and_component_source_options():
    state = create_initial_state(seed_snapshot_id="s0", seed_dev_score=0.5, seed_dev_eval_id="baseline")
    state["candidates"]["C1"] = {
        "candidate_id": "C1",
        "snapshot_id": "s1",
        "parent_ids": ["C0"],
        "status": "accepted",
        "changed_units": ["tools/a.py"],
        "dev_score": 0.75,
        "dev_eval_id": "ev1",
    }
    state["candidates"]["C2"] = {
        "candidate_id": "C2",
        "snapshot_id": "s2",
        "parent_ids": ["C0"],
        "status": "accepted",
        "changed_units": ["prompts/system.md"],
        "dev_score": 0.75,
        "dev_eval_id": "ev2",
    }
    state["accepted_candidate_ids"].extend(["C1", "C2"])

    assert component_source_options(state) == {"tools/a.py": ["C1"], "prompts/system.md": ["C2"]}
    # Ties broken in favor of later accepted candidate (exact match to V2 MeanDevelopmentRanking)
    winner = select_best_candidate(state, direction="maximize")
    assert winner["candidate_id"] == "C2"
    summary = build_history_summary(state, ["train-1"])
    assert "C1" in summary and "C2" in summary and "0.7500" in summary


def test_split_operators_validation_and_retry_across_evolve_diagnose_reflect():
    records: list[tuple[str, object]] = []
    replies: list[str] = []

    def fake_ask(_prompt: str) -> str:
        return replies.pop(0)

    def fake_ctx() -> SimpleNamespace:
        return SimpleNamespace(
            call_id="attempt-1",
            config={},
            llm=SimpleNamespace(ask=fake_ask),
            record=lambda name, val: records.append((name, val)),
        )

    evolver = AutoSaddlerEvolver(session_retries=1)
    reflector = AutoSaddlerReflector(max_evidence_chars=4000, session_retries=1)
    parent_view = ScopeView("s0", {"prompts/system.md": b"Base prompt\n"})

    # 1. Evolve: first reply uses non-accepted candidate -> retried -> second reply valid composition
    replies[:] = [
        json.dumps({"parent_ids": ["C999"], "component_sources": {}, "rationale": "bad"}),
        json.dumps(
            {
                "parent_ids": ["C1", "C2"],
                "component_sources": {"prompts/system.md": "C2"},
                "rationale": "Compose C2 prompt onto C1 tool fix.",
            }
        ),
    ]
    report = evolver.run(
        {
            "parent": parent_view,
            "rollout": {},
            "accepted_candidate_ids": ("C0", "C1", "C2"),
            "component_source_options": {"tools/a.py": ("C1",), "prompts/system.md": ("C2",)},
            "enable_composition": True,
            "train_case_ids": ("t1",),
        },
        fake_ctx(),
    )
    parsed = json.loads(report.plan)
    assert parsed["parent_ids"] == ["C1", "C2"]
    assert parsed["component_sources"] == {"prompts/system.md": "C2"}

    # 2. Reflect: rejects non-training evidence_case_ids, succeeds on retry
    replies[:] = [
        json.dumps(
            {
                "lessons": [
                    {
                        "scope": "case",
                        "attribution": "true_fix",
                        "statement": "Leaked val id",
                        "evidence_case_ids": ["val-1"],
                    }
                ]
            }
        ),
        json.dumps(
            {
                "lessons": [
                    {
                        "scope": "component",
                        "attribution": "true_fix",
                        "statement": "Tool filter prevented pagination miss.",
                        "evidence_case_ids": ["t1"],
                    }
                ]
            }
        ),
    ]
    ref_report = reflector.run(
        {
            "parent": parent_view,
            "rollout": {},
            "train_case_ids": ("t1", "t2"),
            "case_outcomes": {"t1": "fixed", "t2": "still_passing"},
        },
        fake_ctx(),
    )
    ref_parsed = json.loads(ref_report.plan)
    assert len(ref_parsed["lessons"]) == 1
    assert ref_parsed["lessons"][0]["evidence_case_ids"] == ["t1"]


def test_editor_deterministic_composition_applies_writes_and_deletes():
    @dataclass
    class FakeWorkspace:
        files: dict[str, bytes]

        def write_bytes(self, path: str, content: bytes) -> None:
            self.files[path] = content

        def delete(self, path: str) -> None:
            self.files.pop(path, None)

    ws = FakeWorkspace(files={"prompts/system.md": b"old", "skills/obsolete.md": b"drop"})
    recorded: list[tuple[str, object]] = []
    plan = {
        "mode": "compose",
        "parent_ids": ["C1", "C2"],
        "component_sources": {"prompts/system.md": "C2"},
        "writes": {"prompts/system.md": base64.b64encode(b"composed prompt").decode("ascii")},
        "deletes": ["skills/obsolete.md"],
    }
    editor = AutoSaddlerEditor(objective="Compose harness.")
    editor.optimize(
        ws,
        DiagnosisReport(parent_snapshot_id="s1", summary="compose", plan=json.dumps(plan)),
        SimpleNamespace(record=lambda k, v: recorded.append((k, v))),
    )
    assert ws.files == {"prompts/system.md": b"composed prompt"}
    assert recorded and recorded[0][0] == "autosaddler-composition-applied"


def test_example_experiment_config_plans_and_normalizes(tmp_path):
    doc = yaml.safe_load((PROJECT / "examples/searchqa/recipe.yaml").read_text(encoding="utf-8"))
    doc["target"]["runtime"] = {"trusted_model_gateway": True}
    doc["orchestrator"] = {"preset": "autosaddler"}
    doc["scope"] = {
        "editable": ["prompt", "code"],
        "readonly": [],
        "modules": {"instruction": ["prompts/system.md"], "core": ["runtime/agent.py"]},
    }
    cfg_path = tmp_path / "searchqa-autosaddler.yaml"
    cfg_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    planned = plan_experiment(cfg_path, tmp_path / "plan")
    recipe = planned["recipe"]
    assert recipe["orchestrator"]["use"] == "autosaddler"
    assert "seed" not in recipe["orchestrator"]["config"]
    normalized = normalize_recipe(recipe, base_dir=tmp_path / "plan", components=False)
    assert normalized.config["orchestrator"]["use"] == "autosaddler"


def test_finish_no_change_without_validation_report_avoids_invalid_decision():
    from corsi.algorithm.autosaddler.orchestrator import _finish_no_change
    from corsi.contracts.validation import InvalidEvaluationResult

    calls: list[tuple[str, tuple[object, ...], dict[str, object]]] = []

    class FakeRuntime:
        def __init__(self, *, has_val: bool, accept_train_eval: bool = False, fallback_val_ok: bool = False) -> None:
            self._has_val = has_val
            self._accept_train_eval = accept_train_eval
            self._fallback_val_ok = fallback_val_ok

        def terminal(self, _attempt: str) -> None:
            return None

        def stop_reason(self) -> None:
            return None

        def validation_report(self, _parent: str) -> dict[str, object]:
            if not self._has_val:
                raise InvalidEvaluationResult("no val report for unvalidated parent")
            return {"snapshot_id": _parent}

        def evaluate(self, eval_id: str, snapshot_id: str, split: str) -> dict[str, object]:
            calls.append(("evaluate", (eval_id, snapshot_id, split), {}))
            if self._fallback_val_ok:
                self._has_val = True
                return {"complete": True, "snapshot_id": snapshot_id}
            return {"complete": False}

        def finish_attempt(self, *args: object, **kwargs: object) -> None:
            if kwargs.get("parent_train_evaluation") and not self._accept_train_eval:
                raise InvalidEvaluationResult("not full formal train")
            calls.append(("finish_attempt", args, kwargs))

        def fail(self, *args: object, **kwargs: object) -> None:
            calls.append(("fail", args, kwargs))

    # 1. Uses kernel-native parent_train_evaluation when formal Train report is available
    _finish_no_change(
        FakeRuntime(has_val=False, accept_train_eval=True),
        "attempt-2",
        "snap-composed",
        "all passed",
        parent_train_evaluation="autosaddler:iter-2:train-before",
    )
    assert calls == [
        (
            "finish_attempt",
            ("attempt-2", "no_change", "all passed"),
            {"parent": "snap-composed", "parent_train_evaluation": "autosaddler:iter-2:train-before"},
        )
    ]

    # 2. Falls back to evaluating composed parent on Val when mini-batch is partial
    calls.clear()
    _finish_no_change(
        FakeRuntime(has_val=False, accept_train_eval=False, fallback_val_ok=True),
        "attempt-2",
        "snap-composed",
        "all passed",
        parent_train_evaluation="autosaddler:iter-2:train-before",
        fallback_val_eval_id="autosaddler:iter-2:parent-val",
    )
    assert calls == [
        ("evaluate", ("autosaddler:iter-2:parent-val", "snap-composed", "val"), {}),
        ("finish_attempt", ("attempt-2", "no_change", "all passed"), {"parent": "snap-composed"}),
    ]

    # 3. Always records terminal failure rather than leaving an orphan or candidate-less rejected_filter
    calls.clear()
    _finish_no_change(FakeRuntime(has_val=False), "attempt-1-reflect", "snap-declined", "reflection recorded", control=True)
    assert calls == [("fail", ("attempt-1-reflect", "no_change: reflection recorded"), {"stage": "diagnose"})]

    # 4. Validated parent records standard no_change
    calls.clear()
    _finish_no_change(FakeRuntime(has_val=True), "attempt-0", "snap-seed", "all passed")
    assert calls == [("finish_attempt", ("attempt-0", "no_change", "all passed"), {"parent": "snap-seed"})]


def test_format_train_report_evidence_enforces_s05_and_extracts_nested_calls():
    from corsi.orchestration.operator.shared.evidence import format_train_report_evidence

    report = {
        "split": "train",
        "items": [
            {
                "task_id": "case-42",
                "repetition": 0,
                "status": "graded",
                "scores": {"correct": 0.0, "f1": 0.4615, "tokens": 4200},
                "public_feedback": "Expected short phrase only.",
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "answer": "Verbose answer (extra commentary).",
                            "output": {
                                "task_prompt": "Return only the short answer.\nQuestion: What is the capital?",
                                "answer": "Verbose answer (extra commentary).",
                                "trace": [
                                    {"type": "message", "message": {"role": "system", "content": "SYS"}},
                                    {
                                        "type": "message",
                                        "message": {
                                            "role": "assistant",
                                            "reasoning_content": "Let me read the skill.",
                                            "content": "",
                                        },
                                    },
                                    {
                                        "type": "runtime_event",
                                        "record": {
                                            "kind": "tool_call",
                                            "executed_name": "read_skill",
                                            "args": {"skill": "main"},
                                            "model_result": "Be concise.",
                                        },
                                    },
                                    {"type": "trusted-gateway", "agent_id": "trusted-gateway"},
                                ],
                            },
                        },
                    },
                    {
                        "stage": "grade",
                        "error": "PRIVATE_GRADE_ERROR",
                        "result": {"scores": {"correct": 0.0}, "feedback": "PRIVATE_GRADE_FEEDBACK"},
                    },
                ],
            }
        ],
    }
    text = format_train_report_evidence(report, metric="correct", max_trace_chars=2000, max_total_chars=8000)
    assert "correct=0.0000" in text
    assert "f1=0.4615" in text
    assert "What is the capital?" in text
    assert "Verbose answer (extra commentary)." in text
    assert "[tool_call:read_skill]" in text
    assert "Expected short phrase only." in text
    assert "PRIVATE_GRADE_ERROR" not in text
    assert "PRIVATE_GRADE_FEEDBACK" not in text
    assert "trusted-gateway" not in text
    assert "SYS" not in text


def test_analyst_consumes_sanitized_rollout_and_finalize_never_keeps_c1():
    from corsi.algorithm.autosaddler.sessions import finalize_selection

    captured_prompts: list[str] = []

    class RecordingModel:
        async def invoke(self, *, messages):
            captured_prompts.append(messages[1]["content"])
            return SimpleNamespace(
                content=json.dumps(
                    {
                        "intent": "Fix prompt formatting",
                        "diagnosis": "Observed verbose output in rollout.",
                        "expected_effect": "Short answer matches benchmark.",
                        "patch_category": "prompt",
                        "patch_subtype": "prompt_rule_addition",
                        "target_case_ids": ["t1"],
                        "edit_plan": "Tighten prompts/system.md.",
                    }
                )
            )

    diagnoser = AutoSaddlerDiagnoser()
    parent_view = SimpleNamespace(snapshot_id="s0", files={"prompts/system.md": b"Base.\n"})
    ctx = SimpleNamespace(
        config={},
        llm=RecordingModel(),
        record=lambda _k, _v: None,
    )
    rollout = {
        "split": "train",
        "items": [
            {
                "task_id": "t1",
                "status": "graded",
                "scores": {"score": 0.0},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {"output": {"answer": "ROLLOUT_OBSERVED_ANSWER", "trace": "ROLLOUT_TRACE"}},
                    },
                    {"stage": "grade", "result": {"feedback": "PRIVATE_LEAK"}},
                ],
            }
        ],
    }
    diagnoser.run(
        DiagnoseInput(
            parent=parent_view,
            rollout=rollout,
            stage_notes={
                "primary_metric": "score",
                "train_case_ids": ("t1",),
                "editable_paths": ("prompts/system.md",),
            },
        ),
        ctx,
    )
    assert captured_prompts
    assert "ROLLOUT_OBSERVED_ANSWER" in captured_prompts[0]
    assert "ROLLOUT_TRACE" in captured_prompts[0]
    assert "PRIVATE_LEAK" not in captured_prompts[0]

    # development_policy="never" delivers accepted C1 directly without falling back to C0
    finished: dict[str, object] = {}

    class FakeFinishRuntime:
        def finish_selected(self, reason, versions, selected, **kwargs):
            finished.update(reason=reason, versions=versions, selected=selected, **kwargs)
            return finished

    state = create_initial_state(seed_snapshot_id="snap-c0", seed_dev_score=None, seed_dev_eval_id=None)
    state["candidates"]["C1"] = {
        "candidate_id": "C1",
        "snapshot_id": "snap-c1",
        "status": "accepted",
        "dev_score": None,
        "dev_eval_id": None,
    }
    state["accepted_candidate_ids"].append("C1")
    state["last_resulting_cid"] = "C1"
    result = finalize_selection(
        FakeFinishRuntime(),
        {"development_policy": "never"},
        state,
        reason="max_iterations",
        metric="score",
        direction="maximize",
    )
    assert result["selected"] == "snap-c1"
    assert result["selected_evaluation"] is None
    assert result["autosaddler_selected_candidate"] == "C1"
