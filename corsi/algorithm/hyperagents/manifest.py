# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for hyperagents."""

ORCHESTRATORS = {
    "hyperagents": "corsi.algorithm.hyperagents.orchestrator",
}

CHECKPOINTS = {
    "hyperagents": "corsi.algorithm.hyperagents.checkpoint",
}

OPERATORS = (
    (
        "select",
        "hyperagents_parent_selector",
        "corsi.algorithm.hyperagents.operators.select.hyperagents_parent_selector",
        "HyperAgentsParentSelector",
    ),
    (
        "diagnose",
        "hyperagents_meta_reflect",
        "corsi.algorithm.hyperagents.operators.diagnose.hyperagents_meta_reflect",
        "HyperAgentsMetaDiagnose",
    ),
)
