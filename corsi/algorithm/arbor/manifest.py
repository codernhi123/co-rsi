# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for arbor."""

ORCHESTRATORS = {
    "arbor": "corsi.algorithm.arbor.orchestrator",
}

CHECKPOINTS = {
    "arbor": "corsi.algorithm.arbor.checkpoint",
}

OPERATORS = (
    ("diagnose", "arbor_planner", "corsi.algorithm.arbor.operators.diagnose.arbor_planner", "ArborPlanner"),
    ("optimize", "arbor_executor", "corsi.algorithm.arbor.operators.optimize.arbor_executor", "ArborAgenticExecutor"),
)

READONLY_ROLES = (
    (
        "distiller",
        "arbor_distiller",
        "corsi.algorithm.arbor.operators.diagnose.arbor_distiller",
        "ArborDistiller",
        True,
    ),
    (
        "propagator",
        "arbor_propagator",
        "corsi.algorithm.arbor.operators.diagnose.arbor_propagator",
        "ArborPropagator",
        False,
    ),
    (
        "decider",
        "arbor_decider",
        "corsi.algorithm.arbor.operators.diagnose.arbor_decider",
        "ArborDecider",
        False,
    ),
)
