# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated unit tests for JEV diagnostics, trace extraction, and hook live guards."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from corsi.algorithm.model_harness_rsi.model_data import (
    compute_blind_slice_diagnostics,
    extract_decision_records_from_rollout,
)
from corsi.algorithm.model_harness_rsi.operators.diagnose.component_rca import ComponentDiagnose
from corsi.algorithm.model_harness_rsi.operators.diagnose.jev_slice_diagnoser import JevSliceDiagnoser
from corsi.algorithm.model_harness_rsi.operators.filter.jev_hook_live_guard import JevHookLiveGuard
from corsi.contracts.model_rsi import ModelRef
from corsi.contracts.models import FileChange, OperatorContext, ScopeView
from corsi.harness.liteagent import RESOURCES as LITEAGENT_RESOURCES
from corsi.harness.liteagent import materialize as materialize_liteagent

pytestmark = pytest.mark.unit


def _make_rollout_item(
    task_id: str,
    *,
    em: float,
    tokens: float,
    pred_idx: int,
    probs: list[float] | None = None,
    hook: str = "before_final",
) -> dict:
    return {
        "task_id": task_id,
        "status": "graded",
        "scores": {"exact_match": em, "f1": em, "tokens": tokens},
        "calls": [
            {
                "stage": "execute",
                "result": {
                    "output": {
                        "task_prompt": f"Solve {task_id}",
                        "answer": "answer",
                        "tokens": tokens,
                        "trace": [
                            {
                                "type": "runtime_event",
                                "record": {
                                    "kind": "jev_gate_decision",
                                    "hook": hook,
                                    "predicted_index": pred_idx,
                                    "probs": probs or [0.5, 0.5],
                                    "candidates": [
                                        "accept: answer is verified",
                                        "continue: run another retrieval step",
                                    ],
                                    "prompt": f"Prompt for {task_id}",
                                },
                            }
                        ],
                    }
                },
            }
        ],
    }


def test_component_diagnose_compact_trace_and_m_to_h_pruning_directive(tmp_path: Path) -> None:
    baseline_file = tmp_path / "no_jev_train_baseline.json"
    baseline_file.write_text(json.dumps({"solved_ids": ["t_disagree"]}), encoding="utf-8")
    captured_messages = []

    class _FakeWorkerModel:
        async def invoke(self, *, messages):
            captured_messages.append(messages)
            payload = json.dumps(
                {
                    "summary": "Prune redundant after_tool hints and enforce exact <answer> tag.",
                    "findings": [
                        {
                            "observation": "t_disagree failed due to verbose answer and after_tool over-looping.",
                            "hypothesis": "Tighten prompts/system.md and middleware/jev_gate_config.yaml.",
                            "task_ids": ["t_disagree"],
                            "paths": ["prompts/system.md"],
                            "components": ["instructions"],
                            "insufficient_evidence": "",
                        }
                    ],
                }
            )
            return dict(
                output=payload,
                error=None,
                records=[dict(operation="ask")],
                agent_usage=dict(complete=True, call_count=1, usage=dict(input_tokens=10, output_tokens=20)),
            )

    op = ComponentDiagnose(
        policy={
            "strategy": "component_rca",
            "edit_budget": 10,
            "max_evidence_chars": 40000,
            "compact_trace_evidence": True,
            "no_jev_baseline_path": str(baseline_file),
            "modules": {"instructions": ["prompts/system.md"]},
            "editable": ["prompt"],
            "readonly": ["tool"],
        },
        declarations={"prompt": ["prompts/**"], "tool": ["tools/**"]},
    )
    parent = ScopeView("snap-parent", {"prompts/system.md": b"Be concise."})
    rollout = {
        "split": "train",
        "snapshot_id": "snap-parent",
        "items": [
            {
                "task_id": "t_disagree",
                "status": "graded",
                "scores": {"exact_match": 0.0, "f1": 0.67},
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "output": {
                                "task_prompt": "Test question",
                                "answer": "<answer>Sonic the Hedgehog</answer>",
                                "usage": {"llm_calls": 9, "total_tokens": 22000},
                                "trace": [
                                    {"type": "tool_call", "args": {"command": "grep Sonic"}, "result": "Sonic"},
                                    {
                                        "type": "runtime_event",
                                        "record": {
                                            "kind": "jev_gate_decision",
                                            "hook": "after_tool",
                                            "action": "need_more_hops",
                                            "confidence": 0.91,
                                        },
                                    },
                                ],
                            }
                        },
                    }
                ],
            }
        ],
    }
    from corsi.contracts.models import DiagnoseInput

    artifacts = {}
    ctx = OperatorContext(
        call_id="att:diagnose",
        llm=_FakeWorkerModel(),
        record=artifacts.__setitem__,
    )
    req = DiagnoseInput(
        parent=parent,
        rollout=rollout,
        coevolution_handoff={"m_to_h_pruning_active": True, "model_promoted_total": 1},
    )
    report = op.run(req, ctx)
    assert len(report.findings) == 1
    sys_msg = captured_messages[0][0]["content"]
    user_msg = captured_messages[0][1]["content"]
    assert "Explicit M -> H Reverse Pruning Directive" in sys_msg
    assert "Disagreement-Aware Diagnosis Priority" in sys_msg
    assert "disagreement_vs_no_jev" in user_msg
    assert "t_disagree" in user_msg
    assert "trace_summary" in user_msg
    assert "tool: `grep Sonic` -> Sonic" in user_msg
    assert "jev(after_tool): need_more_hops (p=0.91)" in user_msg


def test_trace_bridge_cost_aware_rewards_anti_cheat_and_counterfactual() -> None:
    rollout = {
        "snapshot_id": "snap-p2a",
        "items": [
            _make_rollout_item("t_rescue", em=1.0, tokens=800.0, pred_idx=1, probs=[0.45, 0.55]),
            _make_rollout_item("t_slow", em=1.0, tokens=2200.0, pred_idx=0, probs=[0.90, 0.10]),
            _make_rollout_item("t_disagree", em=0.0, tokens=100.0, pred_idx=1, probs=[0.30, 0.70]),
            _make_rollout_item("t_hard", em=0.0, tokens=50.0, pred_idx=0, probs=[0.85, 0.15]),
        ],
    }
    baseline_tasks = {
        "t_rescue": {"exact_match": 0.0, "f1": 0.0, "tokens": 1200},
        "t_slow": {"exact_match": 1.0, "f1": 1.0, "tokens": 1800},
        "t_disagree": {"exact_match": 1.0, "f1": 1.0, "tokens": 1000},
        "t_hard": {"exact_match": 0.0, "f1": 0.0, "tokens": 900},
    }
    records = extract_decision_records_from_rollout(
        rollout,
        no_jev_baseline_tasks=baseline_tasks,
        enable_cost_aware_rewards=True,
    )
    by_task = {r["origin_task_id"]: r for r in records}

    r_rescue = by_task["t_rescue"]["candidate_rewards"]
    assert r_rescue[1] > 1.25
    assert r_rescue[0] == 0.0
    assert by_task["t_rescue"]["boundary_uncertain"] is True
    assert by_task["t_rescue"]["sample_weight"] == 2

    r_slow = by_task["t_slow"]["candidate_rewards"]
    assert 0.5 <= r_slow[0] < 1.0

    r_disagree = by_task["t_disagree"]["candidate_rewards"]
    assert r_disagree[0] == 1.0
    assert r_disagree[1] == -0.5

    r_hard = by_task["t_hard"]["candidate_rewards"]
    assert r_hard == [0.0, 1.0]


def test_jev_slice_diagnoser_enables_cost_aware_rl_plan(tmp_path: Path) -> None:
    baseline_path = tmp_path / "no_jev_train_baseline.json"
    baseline_path.write_text(
        json.dumps({"tasks": {"t1": {"exact_match": 1.0, "f1": 1.0, "tokens": 900}}}),
        encoding="utf-8",
    )
    diagnoser = JevSliceDiagnoser(
        no_jev_baseline_path=str(baseline_path),
        enable_cost_aware_rewards=True,
    )
    rollout = {
        "snapshot_id": "snap-1",
        "items": [
            {
                **_make_rollout_item("t1", em=0.0, tokens=1100.0, pred_idx=1),
                "slices": {"category": "jev_before_final"},
            }
        ],
    }
    ctx = OperatorContext(call_id="diag-p2")
    parent = ScopeView(
        snapshot_id="snap-1",
        files={
            "model/checkpoint_ref.json": ModelRef(
                model_id="seed", base_model="portable-jev-seed", format="portable_json_weights"
            ).to_bytes()
        },
    )
    report = diagnoser.diagnose(parent, rollout, ctx)
    plan = json.loads(report.plan)
    assert plan["method"] == "jev_candidate_rl"
    assert plan["trace_bridge_count"] >= 1
    assert "candidate_rewards" in plan["trace_bridge_samples"][0]


def test_blind_slice_diagnostics_flags_lower_kl_with_hard_accuracy_regression() -> None:
    prev_rollout = {
        "items": [
            {
                "task_id": f"p-{i}",
                "status": "graded",
                "scores": {"hard_accuracy": 1.0 if i < 8 else 0.0, "kl_loss": 0.90, "interface_valid": 1.0},
                "public_feedback": {"category": "permission_boundary"},
            }
            for i in range(10)
        ]
    }
    curr_rollout = {
        "items": [
            {
                "task_id": f"p-{i}",
                "status": "graded",
                "scores": {"hard_accuracy": 1.0 if i < 6 else 0.0, "kl_loss": 0.55, "interface_valid": 1.0},
                "public_feedback": {"category": "permission_boundary"},
            }
            for i in range(10)
        ]
    }
    diag_rows = compute_blind_slice_diagnostics(curr_rollout, previous_rollouts=[prev_rollout])
    assert len(diag_rows) == 1
    row = diag_rows[0]
    assert row.overfit_warning is True
    assert row.flipped_pass_to_fail == ("p-6", "p-7")
    assert row.never_solved_ids == ("p-8", "p-9")


def test_jev_hook_live_guard_blocks_broken_middleware_and_bad_telemetry(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    materialize_liteagent(ws, LITEAGENT_RESOURCES)
    agent_cfg = yaml.safe_load((ws / "agent.yaml").read_text(encoding="utf-8"))
    agent_cfg["rails"] = ["jev_gate"]
    (ws / "agent.yaml").write_text(yaml.safe_dump(agent_cfg, sort_keys=False), encoding="utf-8")

    files = {}
    for p in ws.rglob("*"):
        if p.is_file():
            files[p.relative_to(ws).as_posix()] = p.read_bytes()

    parent = ScopeView(snapshot_id="parent-1", files=files)
    guard = JevHookLiveGuard(require_jev_gate=True, max_interface_mismatch_rate=0.0)

    assert guard.check(parent, parent, (), {"items": []}, None).accepted is True

    bad_syntax_files = dict(files)
    bad_syntax_files["middleware/jev_gate.py"] = b"async def before_final(:\n    pass\n"
    bad_view = ScopeView(snapshot_id="cand-bad-syntax", files=bad_syntax_files)
    res_syntax = guard.check(parent, bad_view, (FileChange("middleware/jev_gate.py", "modified"),), {}, None)
    assert res_syntax.accepted is False
    assert "Invalid syntax" in res_syntax.reason

    no_mw_files = dict(files)
    no_mw_cfg = dict(agent_cfg, rails=[])
    no_mw_files["agent.yaml"] = yaml.safe_dump(no_mw_cfg, sort_keys=False).encode("utf-8")
    res_mw = guard.check(parent, ScopeView("cand-no-mw", no_mw_files), (), {}, None)
    assert res_mw.accepted is False
    assert "jev_gate" in res_mw.reason

    bad_rollout = {
        "items": [
            {
                "calls": [
                    {
                        "stage": "execute",
                        "result": {
                            "output": {
                                "jev_telemetry": {
                                    "gate_calls": 1,
                                    "fallback_errors": 1,
                                    "mean_latency_ms": 4.0,
                                    "interface_valid": 0.0,
                                }
                            }
                        },
                    }
                ]
            }
        ]
    }
    res_timr = guard.check(parent, parent, (), bad_rollout, None)
    assert res_timr.accepted is False
    assert "TIMR" in res_timr.reason


def test_jev_hook_live_guard_require_all_hooks_enabled_blocks_disabling() -> None:
    guard = JevHookLiveGuard(require_jev_gate=True, require_all_hooks_enabled=True)
    valid_gate_py = (
        b"async def before_tool(n, a, c): return None\n"
        b"async def after_tool(n, a, r, c): return None\n"
        b"async def before_final(ans, c): return None\n"
    )
    base_files = {
        "components.yaml": b"schema_version: 1\n",
        "agent.yaml": b"prompts:\n  system: prompts/system.md\ntools: [shell]\nrails: [jev_gate]\nskills: []\n",
        "prompts/system.md": b"system\n",
        "runtime/agent.py": b"def run(): pass\n",
        "middleware/jev_gate.py": valid_gate_py,
        "middleware/jev_gate_config.yaml": (
            b"enable_tool_gate: true\nenable_after_tool_gate: true\nmax_continues: 1\nconfidence_threshold: 0.6\n"
        ),
    }
    parent = ScopeView("p0", base_files)

    assert guard.check(parent, ScopeView("c0", dict(base_files)), (), {}, None).accepted is True

    bad_at = dict(base_files)
    bad_at["middleware/jev_gate_config.yaml"] = (
        b"enable_tool_gate: true\nenable_after_tool_gate: false\nmax_continues: 1\n"
    )
    decision = guard.check(parent, ScopeView("c1", bad_at), (), {}, None)
    assert decision.accepted is False
    assert "enable_after_tool_gate" in decision.reason

    bad_bf = dict(base_files)
    bad_bf["middleware/jev_gate_config.yaml"] = (
        b"enable_tool_gate: true\nenable_after_tool_gate: true\nmax_continues: 0\n"
    )
    decision = guard.check(parent, ScopeView("c2", bad_bf), (), {}, None)
    assert decision.accepted is False
    assert "max_continues" in decision.reason

    bad_py = dict(base_files)
    bad_py["middleware/jev_gate.py"] = (
        b"async def before_tool(n, a, c): return None\nasync def before_final(ans, c): return None\n"
    )
    decision = guard.check(parent, ScopeView("c3", bad_py), (), {}, None)
    assert decision.accepted is False
    assert "disabled required JEV hook(s): ['after_tool']" in decision.reason

    bad_thresh = dict(base_files)
    bad_thresh["middleware/jev_gate_config.yaml"] = (
        b"enable_tool_gate: true\nenable_after_tool_gate: true\nmax_continues: 1\nconfidence_threshold: 0.85\n"
    )
    decision = guard.check(parent, ScopeView("c4", bad_thresh), (), {}, None)
    assert decision.accepted is False
    assert "confidence_threshold" in decision.reason

    bad_after_threshold = dict(base_files)
    bad_after_threshold["middleware/jev_gate_config.yaml"] += b"after_tool_threshold: 0.85\n"
    decision = guard.check(parent, ScopeView("c-after-threshold", bad_after_threshold), (), {}, None)
    assert decision.accepted is False
    assert "after_tool_threshold" in decision.reason

    with_skills = dict(base_files)
    with_skills["agent.yaml"] = (
        b"prompts:\n  system: prompts/system.md\ntools: [shell]\nrails: [jev_gate]\nskills: [main]\n"
    )
    parent_with_skills = ScopeView("p_sk", with_skills)
    stripped_skills = dict(base_files)
    decision = guard.check(parent_with_skills, ScopeView("c5", stripped_skills), (), {}, None)
    assert decision.accepted is False
    assert "skills must not be stripped" in decision.reason
