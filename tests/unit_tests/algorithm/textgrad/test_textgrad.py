# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for TextGrad configuration, prompts, operators, checkpoint, and Experiment planning."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.textgrad import prompt_templates
from corsi.algorithm.textgrad.checkpoint import CHECKPOINT
from corsi.algorithm.textgrad.config import PLAN, normalize_config, prepare
from corsi.algorithm.textgrad.operators.diagnose.textgrad_backward import TextGradBackwardDiagnoser
from corsi.algorithm.textgrad.operators.optimize.textgrad_updater import TextGradOptimizer
from corsi.application.experiment import plan_experiment
from corsi.contracts.models import (
    DiagnoseInput,
    DiagnosisReport,
    EditTask,
    FileState,
    OperatorContext,
    ScopeSpec,
    Snapshot,
)
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.kernel.recipe import RecipeError, normalize_recipe
from corsi.orchestration.scope_limit import load_scope_limit
from corsi.substrate.configuration import ConfigurationError
from corsi.substrate.storage.scope_guard import ScopeGuard
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


class _FakeModel:
    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.calls: list[list[dict]] = []

    async def invoke(self, *, messages):
        self.calls.append(messages)
        reply = self.responses.pop(0) if self.responses else ""
        return SimpleNamespace(content=reply, finish_reason="stop")


class _FakeWorkspace:
    parent_id = "snap-0"

    def __init__(self, files: dict[str, bytes], editable: set[str]):
        self.files = dict(files)
        self.editable = set(editable)
        self.written: dict[str, bytes] = {}

    def access(self, path: str) -> str:
        return "editable" if path in self.editable else "readonly"

    def read_bytes(self, path: str) -> bytes:
        return self.files[path]

    def write_bytes(self, path: str, content: bytes) -> None:
        self.files[path] = content
        self.written[path] = content


def _make_ctx(model, primary_metric: str = "score"):
    artifacts: dict[str, dict] = {}

    def record(name: str, payload: dict):
        artifacts[name] = payload

    return (
        OperatorContext(
            call_id="attempt-0:op",
            config={"primary_metric": primary_metric},
            llm=model,
            record=record,
        ),
        artifacts,
    )


def test_config_normalization_and_validation_errors():
    cfg = normalize_config({})
    assert cfg["max_epochs"] == 3
    assert cfg["batch_size"] == 3
    assert cfg["steps_per_epoch"] == 4
    assert cfg["backward_hops"] == 2
    assert cfg["gradient_reduction"] == "sum"
    assert cfg["run_validation"] is True

    with pytest.raises(ValueError, match="backward_hops"):
        normalize_config({"backward_hops": 3})
    with pytest.raises(ValueError, match="gradient_reduction"):
        normalize_config({"gradient_reduction": "median"})
    with pytest.raises(ValueError, match="new_variable_tags"):
        normalize_config({"new_variable_tags": ["<A>", "<A>"]})
    with pytest.raises(ValueError, match="constraints"):
        normalize_config({"constraints": [""]})
    with pytest.raises(ValueError, match="run_validation"):
        normalize_config({"run_validation": "yes"})


def test_prepare_checks_train_and_validation_splits():
    train = [SimpleNamespace(split="train", task_id="t1")]
    val = [SimpleNamespace(split="val", task_id="v1")]

    with pytest.raises(ValueError, match="nonempty Train"):
        prepare({}, operators={}, tasks=val)
    with pytest.raises(ValueError, match="nonempty Validation"):
        prepare({"run_validation": True}, operators={}, tasks=train)

    norm, identity, ok = prepare({"run_validation": False}, operators={}, tasks=train)
    assert ok is True
    assert norm["run_validation"] is False
    assert "textgrad" in identity

    norm2, _, ok2 = prepare({"run_validation": True}, operators={}, tasks=train + val)
    assert ok2 is True
    assert norm2["run_validation"] is True


def test_prompt_templates_and_tag_extraction():
    long_text = " ".join(f"w{i}" for i in range(40))
    short = prompt_templates.short_variable_value(long_text, n_words_offset=5)
    assert "(...)" in short

    tgd_user = prompt_templates.build_tgd_user_prompt(
        variable_desc="system prompt",
        variable_value="Answer concisely.",
        variable_grad="<FEEDBACK>Add step-by-step reasoning</FEEDBACK>",
        start_tag="<IMPROVED_VARIABLE>",
        end_tag="</IMPROVED_VARIABLE>",
        constraints=["Keep under 200 words."],
        in_context_examples=["Example prompt"],
        past_values=["Old prompt v0"],
        gradient_memory=["Past grad 1"],
    )
    assert "<CONSTRAINTS>" in tgd_user
    assert "<EXAMPLES>" in tgd_user
    assert "<PAST_ITERATIONS>" in tgd_user
    assert "<PAST_FEEDBACKS>" in tgd_user

    raw = "Reasoning...\n<IMPROVED_VARIABLE>\nThink step by step.\n</IMPROVED_VARIABLE>\nDone."
    assert prompt_templates.extract_improved_variable(raw, "<IMPROVED_VARIABLE>", "</IMPROVED_VARIABLE>") == (
        "Think step by step."
    )
    assert prompt_templates.extract_improved_variable("missing tags", "<IMPROVED_VARIABLE>", "</IMPROVED_VARIABLE>") is None


def test_backward_diagnoser_two_hop_and_mean_reduction():
    parent = Snapshot(
        "snap-0",
        None,
        "snap-0",
        {"prompts/system.md": FileState(b"Answer briefly.")},
    )
    rollout = {
        "split": "train",
        "conditions": {"metrics": {"score": {"direction": "maximize"}}},
        "items": [
            {
                "task_id": "t1",
                "status": "graded",
                "scores": {"score": 0.0},
                "public_feedback": {"expected": "42"},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {"output": {"task_prompt": "What is 6*7?", "answer": "41"}},
                    }
                ],
            },
            {
                "task_id": "t2",
                "status": "graded",
                "scores": {"score": 1.0},
                "public_feedback": {"expected": "4"},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {"output": {"task_prompt": "What is 2+2?", "answer": "4"}},
                    }
                ],
            },
        ],
    }

    # 2 items * (Hop 1 + Hop 2) + 1 mean reduction = 5 calls
    model = _FakeModel(
        [
            "Hop1 grad item 1",
            "Hop2 grad item 1",
            "Hop1 grad item 2",
            "Hop2 grad item 2",
            "Reduced batch gradient",
        ]
    )
    ctx, _ = _make_ctx(model)
    diagnoser = TextGradBackwardDiagnoser()
    report = diagnoser.run(
        DiagnoseInput(
            parent=parent,
            rollout=rollout,
            stage_notes={
                "textgrad": {
                    "target_paths": ["prompts/system.md"],
                    "backward_hops": 2,
                    "gradient_reduction": "mean",
                    "skip_perfect_samples": False,
                    "max_evidence_chars": 8000,
                    "max_trace_chars": 1000,
                }
            },
        ),
        ctx,
    )
    plan = json.loads(report.summary)
    assert plan["schema"] == PLAN
    assert len(model.calls) == 5
    var_entry = plan["variables"]["prompts/system.md"]
    assert var_entry["gradient_count"] == 2
    assert var_entry["raw_gradient_text"] == "Reduced batch gradient"
    assert "What is 6*7?" in var_entry["aggregated_gradient_context"]


def test_backward_diagnoser_skips_perfect_and_supports_one_hop():
    parent = Snapshot(
        "snap-0",
        None,
        "snap-0",
        {"prompts/system.md": FileState(b"Answer briefly.")},
    )
    rollout = {
        "split": "train",
        "conditions": {"metrics": {"score": {"direction": "maximize"}}},
        "items": [
            {
                "task_id": "t1",
                "status": "graded",
                "scores": {"score": 1.0},
                "calls": [{"stage": "execute", "result": {"output": {"task_prompt": "Q1", "answer": "A1"}}}],
            },
            {
                "task_id": "t2",
                "status": "graded",
                "scores": {"score": 0.0},
                "calls": [{"stage": "execute", "result": {"output": {"task_prompt": "Q2", "answer": "wrong"}}}],
            },
        ],
    }
    model = _FakeModel(["Direct 1-hop grad for t2"])
    ctx, _ = _make_ctx(model)
    report = TextGradBackwardDiagnoser().run(
        DiagnoseInput(
            parent=parent,
            rollout=rollout,
            stage_notes={
                "textgrad": {
                    "target_paths": ["prompts/system.md"],
                    "backward_hops": 1,
                    "gradient_reduction": "sum",
                    "skip_perfect_samples": True,
                    "perfect_score_threshold": 1.0,
                }
            },
        ),
        ctx,
    )
    plan = json.loads(report.summary)
    assert len(model.calls) == 1
    assert plan["n_skipped_perfect"] == 1
    assert plan["variables"]["prompts/system.md"]["gradient_count"] == 1


def test_optimizer_applies_update_with_retry_and_rejects_readonly():
    plan = {
        "schema": PLAN,
        "variables": {
            "prompts/system.md": {
                "role_description": "system prompt",
                "current_text": "Old prompt\n",
                "aggregated_gradient_context": "<FEEDBACK>Be explicit about format.</FEEDBACK>",
                "raw_gradient_text": "Be explicit about format.",
                "gradient_count": 1,
            }
        },
    }
    diagnosis = DiagnosisReport("snap-0", json.dumps(plan))

    # Retry succeeds on second attempt
    model = _FakeModel(["No tags here", "<IMPROVED_VARIABLE>New explicit prompt</IMPROVED_VARIABLE>"])
    ws = _FakeWorkspace({"prompts/system.md": b"Old prompt\n"}, editable={"prompts/system.md"})
    ctx, _ = _make_ctx(model)
    TextGradOptimizer().edit(
        ws,
        EditTask(
            instruction=diagnosis.summary,
            stage_notes={
                "textgrad": {
                    "constraints": ["Keep concise."],
                    "max_parse_retries": 1,
                    "momentum_history": {"prompts/system.md": ["Seed v0"]},
                    "gradient_memory_history": {"prompts/system.md": ["Prev feedback"]},
                }
            },
        ),
        ctx,
    )
    assert len(model.calls) == 2
    assert ws.written["prompts/system.md"] == b"New explicit prompt\n"
    assert "<PAST_ITERATIONS>" in model.calls[0][1]["content"]
    assert "<PAST_FEEDBACKS>" in model.calls[0][1]["content"]
    assert "<CONSTRAINTS>" in model.calls[0][1]["content"]

    # Readonly path is rejected
    ro_ws = _FakeWorkspace({"prompts/system.md": b"Old prompt\n"}, editable=set())
    ro_ctx, _ = _make_ctx(_FakeModel([]))
    with pytest.raises(InvalidOperatorOutput, match="not editable"):
        TextGradOptimizer().edit(ro_ws, EditTask(instruction=diagnosis.summary), ro_ctx)

    # Invalid optimization_object config is rejected
    with pytest.raises(ConfigurationError):
        TextGradOptimizer.normalize_config({"optimization_object": {"kind": "code", "paths": ["a.py"]}}, base_dir=PROJECT)


def test_searchqa_example_planning_and_scope_limit(tmp_path):
    assert load_scope_limit("textgrad") == {"editable": ["prompt"], "readonly": []}

    example = PROJECT / "examples/searchqa/variants/liteagent-searchqa-textgrad.yaml"
    planned = plan_experiment(example, tmp_path / "plan")
    recipe = planned["recipe"]
    assert recipe["orchestrator"]["use"] == "textgrad"
    assert "seed" not in recipe["orchestrator"]["config"]
    resolved = normalize_recipe(recipe, base_dir=tmp_path / "plan", components=False)
    assert resolved.config["orchestrator"]["use"] == "textgrad"

    # Reject readonly in direct Recipe
    bad_recipe = yaml.safe_load(yaml.safe_dump(recipe))
    bad_recipe["scope"]["readonly"] = ["skills/main/SKILL.md"]
    with pytest.raises(RecipeError, match="scope.readonly: textgrad does not permit readonly"):
        normalize_recipe(bad_recipe, base_dir=tmp_path / "plan", components=False)

    # Checkpoint dump/display sanity
    state = {
        "current": "s1",
        "best": "s1",
        "validated": "s1",
        "current_validation": "v1",
        "best_validation": "v1",
        "eval_ids": ["baseline", "attempt-0:train", "attempt-0:val"],
        "momentum_history": {"prompts/system.md": ["seed"]},
        "gradient_memory": {"prompts/system.md": ["grad"]},
    }
    saved = CHECKPOINT.dump(state)
    assert saved.snapshots == ("s1",)
    assert saved.evaluations == ("baseline", "attempt-0:train", "attempt-0:val", "v1")
    assert CHECKPOINT.display(state)["current_version"] == "s1"
    guard = ScopeGuard(ScopeSpec(["prompts/system.md"], [], []))
    assert guard.resolve("prompts/system.md") == "editable"

    from corsi.algorithm.textgrad import orchestrator as textgrad_orch

    assert textgrad_orch.required_training_splits == frozenset({"train"})
