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
        "harness2_proposer",
        "corsi.algorithm.harness2.operators.diagnose.harness2_proposer",
        "Harness2Proposer",
    ),
    (
        "optimize",
        "harness2_editor",
        "corsi.algorithm.harness2.operators.optimize.harness2_editor",
        "Harness2Editor",
    ),
)

READONLY_ROLES = (
    (
        "composer",
        "harness2_composer",
        "corsi.algorithm.harness2.operators.diagnose.harness2_composer",
        "Harness2Composer",
        False,
    ),
    (
        "blind_selector",
        "harness2_blind_selector",
        "corsi.algorithm.harness2.operators.diagnose.harness2_blind_selector",
        "Harness2BlindSelector",
        False,
    ),
    (
        "reflector",
        "harness2_reflector",
        "corsi.algorithm.harness2.operators.diagnose.harness2_reflector",
        "Harness2Reflector",
        False,
    ),
    (
        "consolidator",
        "harness2_consolidator",
        "corsi.algorithm.harness2.operators.diagnose.harness2_consolidator",
        "Harness2Consolidator",
        False,
    ),
)
