# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for darwinx."""

ORCHESTRATORS = {
    "darwinx": "corsi.algorithm.darwinx.orchestrator",
}

CHECKPOINTS = {
    "darwinx": "corsi.algorithm.darwinx.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "darwinx_analyzer",
        "corsi.algorithm.darwinx.operators.diagnose.darwinx_analyzer",
        "DarwinXAnalyzer",
    ),
    (
        "select",
        "darwinx_complementary_selector",
        "corsi.algorithm.darwinx.operators.select.darwinx_complementary_selector",
        "DarwinXComplementarySelector",
    ),
)

READONLY_ROLES = (
    (
        "merge_planner",
        "darwinx_merge_planner",
        "corsi.algorithm.darwinx.operators.diagnose.darwinx_merge_planner",
        "DarwinXMergePlanner",
        False,
    ),
    (
        "verdict",
        "darwinx_verdict",
        "corsi.algorithm.darwinx.operators.diagnose.darwinx_verdict",
        "DarwinXVerdictJudge",
        False,
    ),
)
