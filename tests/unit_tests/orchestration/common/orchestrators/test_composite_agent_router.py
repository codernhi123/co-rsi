from __future__ import annotations

import pytest

from corsi.orchestration.orchestrator.composite import (
    AdaptiveStageRouter,
    _extract_stage_diagnostics,
    normalize_config,
)
from corsi.substrate.configuration import ConfigurationError


def test_normalize_config_accepts_agent_router_and_rejects_transitions() -> None:
    cfg = normalize_config(
        {
            "mode": "agent_router",
            "outer_rounds": 3,
            "router": {"cooldown_steps": 2, "hysteresis_margin": 0.1, "min_model_visits": 1},
            "stages": [
                {"id": "stage_harness", "phase": "harness"},
                {"id": "stage_model", "phase": "model"},
            ],
        }
    )
    assert cfg["mode"] == "agent_router"
    assert cfg["router"]["cooldown_steps"] == 2
    assert cfg["router"]["hysteresis_margin"] == 0.1

    with pytest.raises(ConfigurationError, match="transitions are only supported when mode is 'dag'"):
        normalize_config(
            {
                "mode": "agent_router",
                "stages": [
                    {"id": "stage_harness", "phase": "harness"},
                    {"id": "stage_model", "phase": "model"},
                ],
                "transitions": [{"from": "stage_harness", "to": "stage_model", "when": "completed"}],
            }
        )


def _two_stages() -> list[dict]:
    return [
        {"id": "stage_harness", "phase": "harness"},
        {"id": "stage_model", "phase": "model"},
    ]


def test_adaptive_stage_router_routes_by_bottleneck_and_cooldown() -> None:
    router = AdaptiveStageRouter(cooldown_steps=2, hysteresis_margin=0.08, min_model_visits=1)
    stages = _two_stages()

    # Step 0: Harness promoted, tool error share dominates -> ride harness streak
    next_id, info = router.select_next_stage(
        current_stage_id="stage_harness",
        stages=stages,
        step_metrics={
            "stage_promoted_count": 1,
            "disagreement_over_gating": 0.05,
            "calibration_drift": 0.05,
            "tool_error_or_miss": 0.45,
            "format_near_miss": 0.20,
            "timr_rate": 0.0,
            "mean_tokens_ratio": 1.0,
        },
        history_steps=[{"stage_id": "stage_harness", "phase": "harness", "metrics": {"stage_promoted_count": 1}}],
        model_promoted_total=0,
        step_index=0,
    )
    assert next_id == "stage_harness"
    assert info["harness_demand"] > info["model_demand"]

    model_bottleneck = {
        "stage_promoted_count": 1,
        "disagreement_over_gating": 0.65,
        "calibration_drift": 0.35,
        "tool_error_or_miss": 0.0,
        "format_near_miss": 0.05,
        "timr_rate": 0.0,
        "mean_tokens_ratio": 1.05,
    }
    harness_step = {"stage_id": "stage_harness", "phase": "harness", "metrics": {"stage_promoted_count": 1}}
    held_stage, held_info = router.select_next_stage(
        current_stage_id="stage_harness",
        stages=stages,
        step_metrics=model_bottleneck,
        history_steps=[harness_step],
        model_promoted_total=0,
        step_index=0,
    )
    assert held_info["model_demand"] > held_info["harness_demand"] + 0.08
    assert held_stage == "stage_harness"

    # The same bottleneck triggers a switch once cooldown is satisfied.
    next_id2, info2 = router.select_next_stage(
        current_stage_id="stage_harness",
        stages=stages,
        step_metrics=model_bottleneck,
        history_steps=[harness_step, harness_step],
        model_promoted_total=0,
        step_index=1,
    )
    assert next_id2 == "stage_model"
    assert info2["reason"] == "switch_to_model_bottleneck_dominant"

    # Step 2: Model just promoted -> M -> H reverse pruning handoff
    next_id3, info3 = router.select_next_stage(
        current_stage_id="stage_model",
        stages=stages,
        step_metrics={
            "stage_promoted_count": 1,
            "disagreement_over_gating": 0.10,
            "calibration_drift": 0.05,
            "tool_error_or_miss": 0.15,
            "format_near_miss": 0.10,
            "timr_rate": 0.0,
            "mean_tokens_ratio": 0.92,
        },
        history_steps=[
            {"stage_id": "stage_harness", "phase": "harness", "metrics": {"stage_promoted_count": 1}},
            {"stage_id": "stage_harness", "phase": "harness", "metrics": {"stage_promoted_count": 1}},
            {"stage_id": "stage_model", "phase": "model", "metrics": {"stage_promoted_count": 1}},
        ],
        model_promoted_total=1,
        step_index=2,
    )
    assert next_id3 == "stage_harness"
    assert info3["reason"] == "m_to_h_pruning_handoff"


def test_extract_stage_diagnostics_computes_failure_attribution_shares() -> None:
    class _DummyScoped:
        last_diagnosis = None
        last_rollout_report = {
            "metrics": {"tokens": 900.0, "timr_rate": 0.0},
            "items": [
                {
                    "status": "graded",
                    "scores": {"exact_match": 0.0, "f1": 0.6},
                    "calls": [
                        {
                            "stage": "execute",
                            "result": {
                                "output": {
                                    "answer": "Paris",
                                    "trace": [
                                        {
                                            "type": "runtime_event",
                                            "record": {
                                                "kind": "jev_gate_decision",
                                                "predicted_index": 1,
                                                "probs": [0.2, 0.8],
                                            },
                                        },
                                        {
                                            "type": "tool_call",
                                            "result": '{"exit_code": 2, "stderr": "No such file or directory"}',
                                        },
                                    ],
                                }
                            },
                        }
                    ],
                },
                {
                    "status": "graded",
                    "scores": {"exact_match": 1.0, "f1": 1.0},
                    "calls": [
                        {
                            "stage": "execute",
                            "result": {
                                "output": {
                                    "answer": "<answer>Lyon</answer>",
                                    "trace": [
                                        {
                                            "type": "runtime_event",
                                            "record": {
                                                "kind": "jev_gate_decision",
                                                "predicted_index": 0,
                                                "probs": [0.9, 0.1],
                                            },
                                        }
                                    ],
                                }
                            },
                        }
                    ],
                },
            ],
        }

    metrics = _extract_stage_diagnostics(_DummyScoped(), {"metrics": {"tokens": 1000.0}})
    assert metrics["disagreement_over_gating"] == 0.5
    assert metrics["tool_error_or_miss"] == 0.5
    assert metrics["format_near_miss"] == 0.5
    assert metrics["mean_tokens_ratio"] == 0.9
    assert metrics["calibration_drift"] > 0.0
