# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for ADAS (Meta Agent Search) config, archive, operators, and built-in policy."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from corsi.algorithm.adas.archive import (
    bootstrap_confidence_interval,
    clean_archive_entry,
    extract_train_metrics,
    format_archive_for_prompt,
    select_top_archive_candidates,
)
from corsi.algorithm.adas.config import PLAN, normalize_config, prepare, validate_loop
from corsi.algorithm.adas.operators.diagnose.adas_meta_agent import (
    ADASMetaAgent,
    _extract_json_object,
)
from corsi.algorithm.adas.operators.optimize.adas_code_applier import ADASCodeApplier
from corsi.application.evolution import compile_policy
from corsi.application.experiment import load_experiment
from corsi.application.native_methods import METHOD_FLOWS, NORMAL_ENDINGS, completed, configure, method_recipe
from corsi.application.recipe.policy import normalize_scope
from corsi.contracts.models import DiagnoseInput, DiagnosisReport, EditTask, OperatorContext, ScopeSpec, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput, validate_diagnosis
from corsi.substrate.storage.scope_guard import ScopeGuard

pytestmark = pytest.mark.unit


class _FakeWorkspace:
    def __init__(self, files: dict[str, bytes], editable: set[str]):
        self._files = dict(files)
        self._editable = set(editable)

    @property
    def parent_id(self) -> str:
        return "snap-root"

    def list_paths(self) -> tuple[str, ...]:
        return tuple(sorted(self._files))

    def access(self, path: str) -> str:
        return "editable" if path in self._editable else "readonly"

    def read_bytes(self, path: str) -> bytes:
        return self._files[path]

    def write_bytes(self, path: str, content: bytes) -> None:
        if self.access(path) != "editable":
            raise PermissionError(f"Path is not editable: {path}")
        self._files[path] = content

    def delete(self, path: str) -> None:
        if self.access(path) != "editable":
            raise PermissionError(f"Path is not editable: {path}")
        del self._files[path]


class _ScriptedModel:
    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.calls: list[list[dict]] = []

    async def invoke(self, *, messages):
        self.calls.append([dict(item) for item in messages])
        if not self.replies:
            raise AssertionError("Unexpected extra model call")
        return SimpleNamespace(content=self.replies.pop(0), finish_reason="stop")


def test_normalize_config_defaults_and_validation():
    cfg = normalize_config({})
    assert cfg["n_generation"] == 30
    assert cfg["reflection_rounds"] == 2
    assert cfg["debug_max"] == 5
    assert cfg["min_valid_score"] == 0.01
    assert cfg["edit_base_policy"] == "root"
    assert cfg["bootstrap_confidence"] == 0.95
    assert cfg["max_evidence_chars"] == 60000
    assert normalize_config({"min_valid_score": None})["min_valid_score"] is None


@pytest.mark.parametrize(
    "bad",
    [
        {"n_generation": 0},
        {"reflection_rounds": -1},
        {"min_valid_score": -0.1},
        {"max_task_failure_rate": 1.5},
        {"edit_base_policy": "invalid"},
        {"bootstrap_confidence": 1.0},
        {"bootstrap_confidence": 0.0},
        {"bootstrap_samples": 5},
        {"initial_name": "   "},
        {"initial_thought": ""},
        {"accept_low_score_on_final_debug": "yes"},
        {"unknown_key": 1},
    ],
)
def test_normalize_config_rejects_invalid_values(bad):
    with pytest.raises(ValueError):
        normalize_config(bad)


def test_validate_loop_and_prepare_checks():
    cfg = normalize_config({"n_generation": 3, "smoke_eval_size": 2, "smoke_min_non_empty": 1})
    validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 1}}}})
    with pytest.raises(ValueError):
        validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 0}, "compute": {"slots": 1}}}})
    with pytest.raises(ValueError):
        validate_loop(cfg, {"scheduling": {"quotas": {"search": {"frontier": 1}, "compute": {"slots": 0}}}})

    train = [SimpleNamespace(split="train", task_id=f"t{i}") for i in range(4)]
    val = [SimpleNamespace(split="val", task_id="v0")]
    prepared_cfg, _, _ = prepare(cfg, operators={}, tasks=[*train, *val])
    assert prepared_cfg["n_generation"] == 3

    with pytest.raises(ValueError, match="train"):
        prepare(cfg, operators={}, tasks=val)
    with pytest.raises(ValueError, match="val"):
        prepare(cfg, operators={}, tasks=train)
    with pytest.raises(ValueError, match="smoke_eval_size"):
        prepare(normalize_config({"smoke_eval_size": 10}), operators={}, tasks=[*train, *val])
    with pytest.raises(ValueError, match="smoke_min_non_empty"):
        prepare(
            normalize_config({"smoke_eval_size": 2, "smoke_min_non_empty": 3}),
            operators={},
            tasks=[*train, *val],
        )


def test_bootstrap_ci_determinism_and_archive_helpers():
    a = bootstrap_confidence_interval([1.0, 0.0, 1.0, 1.0, 0.0], num_samples=500, seed=42)
    b = bootstrap_confidence_interval([1.0, 0.0, 1.0, 1.0, 0.0], num_samples=500, seed=42)
    assert a == b
    assert "95% Bootstrap Confidence Interval:" in a["fitness"]
    assert "%" in a["fitness"]

    # Empty scores respect custom confidence_level
    empty_90 = bootstrap_confidence_interval([], confidence_level=0.90)
    assert empty_90["fitness"].startswith("90% Bootstrap Confidence Interval:")

    raw_scale = bootstrap_confidence_interval([10.0, 12.0, 14.0], num_samples=200, seed=7)
    assert "%" not in raw_scale["fitness"].split("Interval:", 1)[1]

    dirty = {
        "generation": 1,
        "name": "Debate Agent",
        "thought": "Idea",
        "fitness": a["fitness"],
        "reflection": "transient",
        "debug_thought": "transient debug",
        "files": {"runtime/agent.py": "def run(): pass"},
    }
    cleaned = clean_archive_entry(dirty)
    assert "reflection" not in cleaned
    assert "debug_thought" not in cleaned
    assert cleaned["file"] == "runtime/agent.py"
    assert "def run()" in cleaned["code"]

    archive = [
        {"generation": "initial", "snapshot_id": "s0", "score": 0.2, "name": "Init", "thought": "T", "fitness": "20%"},
        {"generation": 1, "snapshot_id": "s1", "score": 0.8, "name": "A1", "thought": "T" * 400, "fitness": "80%"},
        {"generation": 2, "snapshot_id": "s2", "score": 0.6, "name": "A2", "thought": "T" * 400, "fitness": "60%"},
    ]
    bounded = format_archive_for_prompt(archive, max_chars=700)
    parsed = json.loads(bounded)
    assert isinstance(parsed, list)
    assert parsed[0]["name"] == "Init"
    assert len(bounded) <= 700

    # Single oversized entry must still produce valid JSON bounded by max_chars
    huge_single = [
        {
            "generation": "initial",
            "snapshot_id": "s0",
            "score": 0.5,
            "name": "Huge Agent",
            "thought": "Reasoning " * 200,
            "fitness": "50%",
            "files": {"runtime/agent.py": "x = 1\n" * 5000},
        }
    ]
    shrunk = format_archive_for_prompt(huge_single, max_chars=500)
    parsed_single = json.loads(shrunk)
    assert isinstance(parsed_single, list) and len(parsed_single) == 1
    assert len(shrunk) <= 500

    top = select_top_archive_candidates(archive, "s0", "maximize", 2)
    assert top == ["s1", "s0"]
    top_min = select_top_archive_candidates(archive, "s0", "minimize", 2)
    assert top_min == ["s0", "s2"]


def test_extract_json_object_preserves_embedded_markdown_fences():
    raw_with_fences = json.dumps(
        {
            "thought": "Use markdown example:\n```json\n{\"answer\": 42}\n```",
            "name": "Fence Safe Agent",
            "operations": [
                {
                    "op": "write",
                    "path": "prompts/system.md",
                    "content": "Return format:\n```json\n{\"final\": \"...\"}\n```\n",
                }
            ],
        }
    )
    parsed = _extract_json_object(raw_with_fences)
    assert parsed is not None
    assert parsed["name"] == "Fence Safe Agent"
    assert "```json" in parsed["operations"][0]["content"]

    outer_fenced = f"Here is the JSON:\n```json\n{raw_with_fences}\n```"
    parsed_fenced = _extract_json_object(outer_fenced)
    assert parsed_fenced is not None
    assert parsed_fenced["name"] == "Fence Safe Agent"


def test_operator_normalize_config_and_workspace_priority():
    meta_cfg = ADASMetaAgent.normalize_config({"max_evidence_chars": 40000, "edit_budget": 5}, base_dir=Path("."))
    assert meta_cfg["max_evidence_chars"] == 40000
    assert meta_cfg["edit_budget"] == 5
    with pytest.raises(ValueError):
        ADASMetaAgent.normalize_config({"edit_budget": 0}, base_dir=Path("."))

    applier_cfg = ADASCodeApplier.normalize_config({"objective": "Custom objective"}, base_dir=Path("."))
    assert applier_cfg["objective"] == "Custom objective"
    with pytest.raises(ValueError):
        ADASCodeApplier.normalize_config({"objective": 123}, base_dir=Path("."))

    # Large 15 KB editable file must NOT be truncated when max_evidence_chars=30000
    large_code = ("def helper():\n    return 1\n" * 600) + "\ndef tail_marker():\n    return 'INTACT'\n"
    assert len(large_code) > 15000
    parent = ScopeView(
        "snap-root",
        {
            "agent.yaml": b"readonly: " + (b"x" * 10000),
            "runtime/agent.py": large_code.encode("utf-8"),
        },
    )
    model = _ScriptedModel(
        [
            json.dumps(
                {
                    "thought": "Keep intact",
                    "name": "Intact Agent",
                    "operations": [{"op": "write", "path": "runtime/agent.py", "content": large_code}],
                }
            )
        ]
    )
    ctx = OperatorContext(
        call_id="attempt-1-try-1:diagnose",
        config={
            "reflection_rounds": 0,
            "proposal_max_retries": 1,
            "max_evidence_chars": 30000,
            "edit_budget": 6,
        },
        llm=model,
        record=lambda _name, _payload: None,
    )
    req = DiagnoseInput(
        parent=parent,
        rollout={},
        focus_paths=("runtime/agent.py",),
        stage_notes={"mode": "propose", "generation": 1, "archive": ()},
    )
    ADASMetaAgent(edit_budget=6).run(req, ctx)
    sent_prompt = model.calls[0][1]["content"]
    assert "tail_marker" in sent_prompt
    assert "Keep the total number of file operations <= 6." in sent_prompt


def test_meta_agent_multi_turn_reflection_retry_and_debug():
    parent = ScopeView("snap-root", {"prompts/system.md": b"Base prompt\n"})
    replies = [
        "not valid json at all",
        json.dumps({"thought": "Draft thought", "name": "Draft Agent", "code": "Draft prompt v1\n"}),
        json.dumps(
            {
                "reflection": "Add verification step.",
                "thought": "Refined thought 1",
                "name": "Verified Agent",
                "operations": [{"op": "write", "path": "prompts/system.md", "content": "Refined v1\n"}],
            }
        ),
        json.dumps(
            {
                "reflection": "Checked mistakes.",
                "thought": "Refined thought 1",
                "name": "Verified Agent",
                "operations": [{"op": "write", "path": "prompts/system.md", "content": "Refined v2\n"}],
            }
        ),
        json.dumps(
            {
                "debug_thought": "Fixed empty return bug.",
                "thought": "Refined thought 1",
                "name": "Verified Agent",
                "operations": [{"op": "write", "path": "prompts/system.md", "content": "Debugged v3\n"}],
            }
        ),
    ]
    model = _ScriptedModel(replies)
    recorded: dict[str, object] = {}
    ctx = OperatorContext(
        call_id="attempt-2-try-1:diagnose",
        config={
            "objective": "Solve QA tasks accurately.",
            "reflection_rounds": 2,
            "proposal_max_retries": 2,
        },
        llm=model,
        record=lambda name, payload: recorded.__setitem__(name, payload),
    )
    propose_req = DiagnoseInput(
        parent=parent,
        rollout={},
        focus_paths=("prompts/system.md",),
        stage_notes={
            "mode": "propose",
            "generation": 2,
            "example_tasks": ("What is 2+2?",),
            "archive": (
                {
                    "generation": "initial",
                    "name": "Initial",
                    "thought": "Base",
                    "fitness": "95% Bootstrap Confidence Interval: (20.0%, 40.0%), Median: 30.0%",
                    "files": {"prompts/system.md": "Base prompt\n"},
                },
                {
                    "generation": 1,
                    "name": "Prev Gen Agent",
                    "thought": "Prev",
                    "fitness": "95% Bootstrap Confidence Interval: (40.0%, 60.0%), Median: 50.0%",
                    "files": {"prompts/system.md": "Prev prompt\n"},
                },
            ),
        },
    )

    op = ADASMetaAgent()
    report = op.run(propose_req, ctx)
    validate_diagnosis(report, parent_id=parent.snapshot_id, task_ids=(), paths=tuple(parent.files))
    assert report.plan == PLAN
    payload = json.loads(report.summary)
    assert payload["name"] == "Verified Agent"
    assert payload["operations"][0]["content"] == "Refined v2\n"
    # 1 failed JSON + 1 valid propose + 2 reflection turns = 4 calls
    assert len(model.calls) == 4
    # Reflection 1 must include previous generation archive entry
    assert "Prev Gen Agent" in model.calls[2][-1]["content"]

    # Debug turn reuses the same multi-turn msg_list
    debug_ctx = OperatorContext(
        call_id="attempt-2-try-2:diagnose",
        config={"proposal_max_retries": 2},
        llm=model,
        record=lambda name, payload: recorded.__setitem__(name, payload),
    )
    debug_req = DiagnoseInput(
        parent=parent,
        rollout={},
        focus_paths=("prompts/system.md",),
        stage_notes={
            "mode": "debug",
            "messages": tuple(payload["messages"]),
            "last_proposal": {
                "name": payload["name"],
                "thought": payload["thought"],
                "operations": payload["operations"],
            },
            "error_message": "All 0 accuracy",
        },
    )
    debug_report = op.run(debug_req, debug_ctx)
    validate_diagnosis(debug_report, parent_id=parent.snapshot_id, task_ids=(), paths=tuple(parent.files))
    debug_payload = json.loads(debug_report.summary)
    assert debug_payload["mode"] == "debug"
    assert debug_payload["operations"][0]["content"] == "Debugged v3\n"
    assert "All 0 accuracy" in model.calls[4][-1]["content"]


def test_code_applier_enforces_scope_and_schema():
    ws = _FakeWorkspace(
        {"prompts/system.md": b"old\n", "agent.yaml": b"readonly: true\n"},
        editable={"prompts/system.md"},
    )
    recorded: dict[str, object] = {}
    ctx = OperatorContext(
        call_id="attempt-1-try-1:optimize",
        config={},
        record=lambda name, payload: recorded.__setitem__(name, payload),
    )
    applier = ADASCodeApplier()

    good_diag = DiagnosisReport(
        parent_snapshot_id="snap-root",
        summary=json.dumps(
            {
                "schema": PLAN,
                "name": "Good",
                "thought": "T",
                "operations": [{"op": "write", "path": "prompts/system.md", "content": "new\n"}],
            }
        ),
        plan=PLAN,
    )
    applier.optimize(ws, good_diag, ctx)
    assert ws.read_bytes("prompts/system.md") == b"new\n"

    bad_scope_diag = DiagnosisReport(
        parent_snapshot_id="snap-root",
        summary=json.dumps(
            {
                "schema": PLAN,
                "name": "BadScope",
                "thought": "T",
                "operations": [{"op": "write", "path": "agent.yaml", "content": "hacked: true\n"}],
            }
        ),
        plan=PLAN,
    )
    with pytest.raises(InvalidOperatorOutput, match="not editable"):
        applier.optimize(ws, bad_scope_diag, ctx)

    wrong_schema_diag = DiagnosisReport(
        parent_snapshot_id="snap-root",
        summary=json.dumps({"schema": "other", "operations": []}),
        plan="other",
    )
    with pytest.raises(InvalidOperatorOutput, match=PLAN):
        applier.optimize(ws, wrong_schema_diag, ctx)

    # Generic EditTask falls back cleanly to LLMPatchMutator when ctx.llm is available
    fallback_model = _ScriptedModel(
        [json.dumps({"operations": [{"op": "write", "path": "prompts/system.md", "content": "llm-edited\n"}]})]
    )
    fallback_ctx = OperatorContext(
        call_id="attempt-generic:optimize",
        config={},
        llm=fallback_model,
        record=lambda name, payload: recorded.__setitem__(name, payload),
    )
    applier.edit(
        ws,
        EditTask(focus_paths=("prompts/system.md",), instruction="Rewrite system prompt."),
        fallback_ctx,
    )
    assert ws.read_bytes("prompts/system.md") == b"llm-edited\n"
    assert len(fallback_model.calls) == 1


def test_builtin_registration_evolution_policy_and_example_yaml(tmp_path):
    assert METHOD_FLOWS["adas"] == "adas"
    assert "max_generations" in NORMAL_ENDINGS["adas"]
    assert completed(
        {"selected_version": "s1", "reason": "max_generations", "complete_read": True},
        recipe={"orchestrator": {"use": "adas"}},
    )

    overlay = method_recipe("adas")
    assert overlay["orchestrator"]["use"] == "adas"

    declarations = {
        "code": ["runtime/**", "rails/**"],
        "prompt": ["prompts/**"],
        "config": ["agent.yaml"],
    }
    scope_input = {
        "editable": ["code", "prompt"],
        "readonly": ["config"],
        "modules": {"agent_loop": ["runtime/agent.py"], "instruction": ["prompts/system.md"]},
    }
    policy = normalize_scope(
        scope_input,
        strategy="adas",
        declarations=declarations,
        orchestrator={"config": {"max_evidence_chars": 60000}},
    )
    assert policy["strategy"] == "adas"

    with pytest.raises(ValueError):
        normalize_scope(
            {
                "editable": ["prompt"],
                "readonly": [],
                "modules": {"agent_loop": ["runtime/agent.py"]},
            },
            strategy="adas",
            declarations=declarations,
        )

    base_profile = {
        "target": {"backend": "liteagent", "runtime": {"trusted_model_gateway": False}},
        "orchestrator": {"use": "adas", "config": {"max_evidence_chars": 60000}, "operators": {}},
        "scope": scope_input,
        "loop": {"max_attempts": 10},
    }
    with pytest.raises(ValueError, match="trusted_model_gateway"):
        compile_policy(
            base_profile,
            no_access=[],
            declarations=declarations,
            instruction_file="prompts/system.md",
            backend="liteagent",
            method_operators=overlay["orchestrator"]["operators"],
        )

    base_profile["target"]["runtime"]["trusted_model_gateway"] = True
    compiled_scope, compiled_ops = compile_policy(
        base_profile,
        no_access=[],
        declarations=declarations,
        instruction_file="prompts/system.md",
        backend="liteagent",
        method_operators=overlay["orchestrator"]["operators"],
    )
    guard = ScopeGuard(ScopeSpec(compiled_scope["editable"], compiled_scope["readonly"], compiled_scope["no_access"]))
    assert guard.resolve("runtime/agent.py") == "editable"
    assert guard.resolve("prompts/system.md") == "editable"
    assert guard.resolve("agent.yaml") == "readonly"
    assert compiled_ops["diagnose"]["name"] == "ADASMetaAgent"
    assert compiled_ops["diagnose"]["config"]["max_evidence_chars"] == 60000
    assert compiled_ops["optimize"]["name"] == "ADASCodeApplier"

    # Load and configure full SearchQA ADAS Experiment YAML via preset
    example_path = tmp_path / "liteagent-searchqa-adas.yaml"
    example_path.write_text(
        yaml.safe_dump(
            {
                "name": "searchqa-adas",
                "target": {"kind": "agent", "backend": "liteagent", "runtime": {"trusted_model_gateway": True}},
                "scope": scope_input,
                "orchestrator": {"preset": "adas"},
                "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
                "loop": {"max_attempts": 150, "run_seed": 42},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    example_doc = yaml.safe_load(example_path.read_text(encoding="utf-8"))
    assert example_doc["orchestrator"]["preset"] == "adas"
    assert example_doc["target"]["runtime"]["trusted_model_gateway"] is True
    exp = load_experiment(example_path)
    cfg = exp.get("config", exp)
    method_ops = configure(cfg)
    assert method_ops is not None
    assert cfg["orchestrator"]["use"] == "adas"
    assert cfg["orchestrator"]["config"]["max_evidence_chars"] == 60000


def test_extract_train_metrics_includes_failed_items_without_scores_and_redacts_grade_errors():
    report = {
        "split": "train",
        "complete": True,
        "metrics": {"correct": 0.5},
        "conditions": {"metrics": {"correct": {"direction": "maximize"}}},
        "items": [
            {
                "task_id": "t1",
                "status": "graded",
                "scores": {"correct": 1.0},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "status": "completed",
                            "answer": "Paris",
                            "scoring_input": {"status": "completed", "answer": "Paris"},
                        },
                    },
                    {
                        "stage": "grade",
                        "result": {"scores": {"correct": 1.0}, "artifacts": []},
                    },
                ],
            },
            {
                "task_id": "t2",
                "status": "error",
                "failed_stage": "grade",
                "scores": {},
                "calls": [
                    {"stage": "execute", "result": {"status": "completed", "answer": "Lyon"}},
                    {"stage": "grade", "error": "private_secret_answer_should_not_leak"},
                ],
            },
            {
                "task_id": "t3",
                "status": "graded",
                "scores": {"correct": 0.0},
                "calls": [
                    {"stage": "execute", "result": {"status": "completed", "output": {"answer": "", "score": 0.0}}},
                ],
            },
        ],
    }
    metrics = extract_train_metrics(report, "correct", "maximize", bootstrap_samples=100, seed=42)
    assert metrics["non_empty_count"] == 2
    assert metrics["graded_count"] == 2
    assert metrics["failed_count"] == 1
    assert metrics["per_task_scores"] == [1.0, 0.0, 0.0]
    assert all("private_secret_answer_should_not_leak" not in err for err in metrics["error_samples"])


def test_meta_agent_keeps_valid_proposal_when_reflection_raises_invalid_output():
    class _ReflectFailModel:
        def __init__(self):
            self.calls = 0

        async def invoke(self, *, messages):
            self.calls += 1
            if self.calls == 1:
                return SimpleNamespace(
                    content=json.dumps(
                        {
                            "thought": "Valid initial proposal",
                            "name": "Initial Proposal Agent",
                            "operations": [
                                {"op": "write", "path": "prompts/system.md", "content": "Evolved prompt\n"}
                            ],
                        }
                    ),
                    finish_reason="stop",
                )
            raise InvalidOperatorOutput("Model generation did not complete: length")

    parent = ScopeView("snap-root", {"prompts/system.md": b"Base prompt\n"})
    recorded: dict[str, object] = {}
    ctx = OperatorContext(
        call_id="attempt-1-try-1:diagnose",
        config={"reflection_rounds": 2, "proposal_max_retries": 1},
        llm=_ReflectFailModel(),
        record=lambda name, payload: recorded.__setitem__(name, payload),
    )
    req = DiagnoseInput(
        parent=parent,
        rollout={},
        focus_paths=("prompts/system.md",),
        stage_notes={"mode": "propose", "generation": 1, "archive": ()},
    )
    report = ADASMetaAgent().run(req, ctx)
    payload = json.loads(report.summary)
    assert payload["name"] == "Initial Proposal Agent"
    assert payload["operations"][0]["content"] == "Evolved prompt\n"
    assert "adas-reflect-1-fallback" in recorded
