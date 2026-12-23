# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for evo_harness."""

ORCHESTRATORS = {
    "evo_harness": "corsi.algorithm.evo_harness.orchestrator",
}

CHECKPOINTS = {
    "evo_harness": "corsi.algorithm.evo_harness.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "evo_harness_reflection",
        "corsi.algorithm.evo_harness.operators.diagnose.evo_harness_reflection",
        "EvoHarnessReflector",
    ),
    (
        "optimize",
        "evo_harness_curator",
        "corsi.algorithm.evo_harness.operators.optimize.evo_harness_curator",
        "EvoHarnessCurator",
    ),
)
