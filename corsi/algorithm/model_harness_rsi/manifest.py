# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for model_harness_rsi."""

ORCHESTRATORS = {}

CHECKPOINTS = {}

OPERATORS = (
    (
        "diagnose",
        "jev_slice_diagnoser",
        "corsi.algorithm.model_harness_rsi.operators.diagnose.jev_slice_diagnoser",
        "JevSliceDiagnoser",
    ),
    (
        "optimize",
        "model_recipe_optimizer",
        "corsi.algorithm.model_harness_rsi.operators.optimize.model_recipe_optimizer",
        "ModelRecipeOptimizer",
    ),
    (
        "filter",
        "jev_prob_guard",
        "corsi.algorithm.model_harness_rsi.operators.filter.jev_prob_guard",
        "JevProbAndLatencyGuard",
    ),
    (
        "filter",
        "jev_hook_live_guard",
        "corsi.algorithm.model_harness_rsi.operators.filter.jev_hook_live_guard",
        "JevHookLiveGuard",
    ),
    (
        "gate",
        "model_rsi_retention_cost_gate",
        "corsi.algorithm.model_harness_rsi.operators.gate.retention_cost_gate",
        "RetentionCostGate",
    ),
)
