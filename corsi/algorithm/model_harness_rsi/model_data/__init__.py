"""Shared model-evolution diagnostic rows, TIMR tracking, trace bridge, and RL trajectory helpers."""

from .causal_rl_bridge import build_verl_rollout_records
from .slice_diagnostics import (
    SliceDiagnosticRow,
    compute_blind_slice_diagnostics,
    summarize_slice_scores,
)
from .trace_bridge import (
    TraceToJevDatasetBridge,
    extract_decision_records_from_rollout,
    mix_trace_and_anchor_pool,
)

__all__ = [
    "SliceDiagnosticRow",
    "TraceToJevDatasetBridge",
    "build_verl_rollout_records",
    "compute_blind_slice_diagnostics",
    "extract_decision_records_from_rollout",
    "mix_trace_and_anchor_pool",
    "summarize_slice_scores",
]
