# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for skillopt."""

ORCHESTRATORS = {
    "skillopt": "corsi.algorithm.skillopt.orchestrator",
}

CHECKPOINTS = {
    "skillopt": "corsi.algorithm.skillopt.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "skillopt_reflection",
        "corsi.algorithm.skillopt.operators.diagnose.skillopt_reflection",
        "SkillOptDiagnose",
    ),
    ("optimize", "skillopt_update", "corsi.algorithm.skillopt.operators.optimize.skillopt_update", "SkillOptOptimize"),
)
