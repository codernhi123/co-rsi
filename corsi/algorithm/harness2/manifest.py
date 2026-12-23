# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for harness2."""

ORCHESTRATORS = {
    "harness2": "corsi.algorithm.harness2.orchestrator",
}

CHECKPOINTS = {
    "harness2": "corsi.algorithm.harness2.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "harness2_improver",
        "corsi.algorithm.harness2.operators.diagnose.harness2_improver",
        "Harness2Improver",
    ),
    (
        "optimize",
        "harness2_editor",
        "corsi.algorithm.harness2.operators.optimize.harness2_editor",
        "Harness2Editor",
    ),
)
