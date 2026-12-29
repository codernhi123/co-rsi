# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for modular_rsi."""

ORCHESTRATORS = {
    "modular_rsi": "corsi.algorithm.modular_rsi.orchestrator",
}

CHECKPOINTS = {
    "modular_rsi": "corsi.algorithm.modular_rsi.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "modular_rsi_diagnoser",
        "corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_diagnoser",
        "ModularRSIContrastDiagnoser",
    ),
    (
        "optimize",
        "modular_rsi_editor",
        "corsi.algorithm.modular_rsi.operators.optimize.modular_rsi_editor",
        "ModularRSIEditor",
    ),
)

READONLY_ROLES = (
    (
        "efficiency_analyzer",
        "modular_rsi_efficiency_analyzer",
        "corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_efficiency_analyzer",
        "ModularRSIEfficiencyAnalyzer",
        False,
    ),
    (
        "module_router",
        "modular_rsi_module_router",
        "corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_module_router",
        "ModularRSIModuleRouter",
        False,
    ),
    (
        "proposal_clusterer",
        "modular_rsi_proposal_clusterer",
        "corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_proposal_clusterer",
        "ModularRSIProposalClusterer",
        False,
    ),
    (
        "diff_reviewer",
        "modular_rsi_diff_reviewer",
        "corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_diff_reviewer",
        "ModularRSIDiffReviewer",
        False,
    ),
    (
        "integration_analyzer",
        "modular_rsi_integration_analyzer",
        "corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_integration_analyzer",
        "ModularRSIIntegrationAnalyzer",
        False,
    ),
    (
        "merge_analyzer",
        "modular_rsi_merge_analyzer",
        "corsi.algorithm.modular_rsi.operators.diagnose.modular_rsi_merge_analyzer",
        "ModularRSIMergeAnalyzer",
        False,
    ),
)
