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
        "darwinx_proposer",
        "corsi.algorithm.darwinx.operators.diagnose.darwinx_proposer",
        "DarwinXProposer",
    ),
)
