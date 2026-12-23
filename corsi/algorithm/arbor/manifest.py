# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for arbor."""

ORCHESTRATORS = {
    "arbor": "corsi.algorithm.arbor.orchestrator",
}

CHECKPOINTS = {
    "arbor": "corsi.algorithm.arbor.checkpoint",
}

OPERATORS = (
    ("diagnose", "arbor_coordinator", "corsi.algorithm.arbor.operators.diagnose.arbor_coordinator", "ArborCoordinator"),
    ("optimize", "arbor_executor", "corsi.algorithm.arbor.operators.optimize.arbor_executor", "ArborAgenticExecutor"),
)
