from __future__ import annotations

from corsi.algorithm.model_harness_rsi.operators.gate.agent_gate import AgentGate
from corsi.contracts.models import OperatorContext


def _val_report(
    scores: list[int], tokens: float, *, usage_complete: bool = True, statuses: list[str] | None = None
) -> dict:
    statuses = statuses or ["graded"] * len(scores)
    return {
        "split": "val",
        "complete": True,
        "usage_complete": usage_complete,
        "metrics": {"correct": sum(scores) / len(scores), "tokens": tokens},
        "items": [
            {"task_id": f"t-{i}", "repetition": 0, "status": st, "scores": {"correct": sc}}
            for i, (sc, st) in enumerate(zip(scores, statuses, strict=True))
        ],
    }


def test_agent_gate_recovered_usage_opt_in_preserves_ungraded_rejection() -> None:
    parent = _val_report([1, 0, 0, 0], 1000.0)
    cand_recovered = _val_report([1, 1, 0, 0], 1100.0, usage_complete=False)
    cand_failed = _val_report(
        [1, 1, 0, 0], 1100.0, usage_complete=False, statuses=["graded", "graded", "error", "graded"]
    )

    # Default strict S_05 behavior rejects usage_complete=False
    strict_gate = AgentGate(require_strict_improvement=True, minimum_retention=1.0, maximum_token_ratio=1.5)
    assert strict_gate.decide(cand_recovered, parent, None).accepted is False

    # Opt-in allows recovered graded retries, still rejects any non-graded item
    opt_in_gate = AgentGate(
        require_strict_improvement=True,
        minimum_retention=1.0,
        maximum_token_ratio=1.5,
        allow_recovered_incomplete_usage=True,
    )
    assert opt_in_gate.decide(cand_recovered, parent, None).accepted is True
    assert opt_in_gate.decide(cand_failed, parent, None).accepted is False


def test_agent_gate_gain_token_ratio_cap_scales_only_on_strong_gains() -> None:
    gate = AgentGate(
        require_strict_improvement=True,
        minimum_retention=0.95,
        maximum_token_ratio=1.5,
        gain_token_ratio_cap=3.5,
        gain_token_ratio_min_delta=0.05,
    )
    parent = _val_report([1] + [0] * 31, 44000.0)  # 1/32 = 0.03125

    # +1/32 (+0.03125 < 0.05): stays strict at 1.5x -> 1.8x rejected
    small_gain = _val_report([1, 1] + [0] * 30, 44000.0 * 1.8)
    assert gate.decide(small_gain, parent, None).accepted is False

    # +12/32 (+0.375 >= 0.20): unlocks up to 3.5x -> 3.08x accepted with retention=1.0
    strong_gain = _val_report([1] * 13 + [0] * 19, 44000.0 * 3.08)
    assert gate.decide(strong_gain, parent, None).accepted is True

    # +12/32 above cap (3.8x > 3.5x): still rejected
    over_cap = _val_report([1] * 13 + [0] * 19, 44000.0 * 3.8)
    assert gate.decide(over_cap, parent, None).accepted is False


def test_agent_gate_leap_retention_allows_one_regression_on_cold_start() -> None:
    gate = AgentGate(
        require_strict_improvement=True,
        minimum_retention=0.95,
        maximum_token_ratio=1.5,
        gain_token_ratio_cap=3.5,
        gain_token_ratio_min_delta=0.05,
        leap_retention_min_gain=0.15,
    )
    # Parent solves 3/32 (0.09375); losing 1 noisy task -> 13/32 (+0.3125 gain, 2/3=0.667 retention) should promote!
    parent = _val_report([1, 1, 1] + [0] * 29, 44135.5)
    leap_one_miss = _val_report([1, 1, 0] + [1] * 11 + [0] * 18, 85825.5)
    assert gate.decide(leap_one_miss, parent, None).accepted is True

    # Losing 2 tasks (missed=2 > 1) still rejected even with large gain
    leap_two_miss = _val_report([1, 0, 0] + [1] * 12 + [0] * 17, 60000.0)
    assert gate.decide(leap_two_miss, parent, None).accepted is False

    # Small gain (< 0.15) with 1 miss still rejected
    small_gain_miss = _val_report([1, 1, 0] + [1] * 2 + [0] * 27, 45000.0)
    assert gate.decide(small_gain_miss, parent, None).accepted is False


def test_gate_m_to_h_pareto_tie_requires_handoff_retention_and_token_cut() -> None:
    gate = AgentGate(
        require_strict_improvement=True,
        minimum_retention=0.95,
        maximum_token_ratio=1.5,
        pareto_tie_token_ratio=0.85,
        pareto_tie_minimum_retention=1.0,
        pareto_tie_only_after_model_promotion=True,
    )
    parent = _val_report([1, 0], 1000)
    qualifying = _val_report([1, 0], 800)
    from corsi.contracts.models import GateInput

    inactive = OperatorContext(call_id="gate")
    active_ctx = OperatorContext(call_id="gate")
    handoff = {"m_to_h_pruning_active": True}

    assert gate.decide(qualifying, parent, inactive).accepted is False
    assert (
        gate.run(GateInput(candidate_val=_val_report([1, 0], 900), parent_val=parent, coevolution_handoff=handoff),
                 active_ctx).accepted
        is False
    )
    assert (
        gate.run(GateInput(candidate_val=_val_report([0, 1], 800), parent_val=parent, coevolution_handoff=handoff),
                 active_ctx).accepted
        is False
    )
    decision = gate.run(
        GateInput(candidate_val=qualifying, parent_val=parent, coevolution_handoff=handoff),
        active_ctx,
    )
    assert decision.accepted is True
    assert "mode=m_to_h_pareto_tie" in decision.reason
