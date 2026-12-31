# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for wallace."""

ORCHESTRATORS = {
    "wallace": "corsi.algorithm.wallace.orchestrator",
}

CHECKPOINTS = {
    "wallace": "corsi.algorithm.wallace.checkpoint",
}

OPERATORS = (
    (
        "select",
        "wallace_wrs_selector",
        "corsi.algorithm.wallace.operators.select.wallace_wrs_selector",
        "WallaceWRSSelector",
    ),
    (
        "diagnose",
        "wallace_digester",
        "corsi.algorithm.wallace.operators.diagnose.wallace_digester",
        "WallaceDigester",
    ),
    (
        "optimize",
        "wallace_agent_proposer",
        "corsi.algorithm.wallace.operators.optimize.wallace_proposer",
        "WallaceAgentProposer",
    ),
    (
        "filter",
        "wallace_package_guard",
        "corsi.algorithm.wallace.operators.filter.wallace_package_guard",
        "WallacePackageGuard",
    ),
)
