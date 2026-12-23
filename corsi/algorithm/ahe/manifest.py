# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for ahe."""

ORCHESTRATORS = {
    "ahe": "corsi.algorithm.ahe.orchestrator",
}

CHECKPOINTS = {
    "ahe": "corsi.algorithm.ahe.checkpoint",
}

OPERATORS = (
    (
        "select",
        "ahe_current_selector",
        "corsi.algorithm.ahe.operators.select.ahe_current_selector",
        "AHECurrentSelector",
    ),
    ("diagnose", "ahe_debugger", "corsi.algorithm.ahe.operators.diagnose.ahe_debugger", "AHEDebugger"),
    (
        "optimize",
        "ahe_agentic_mutator",
        "corsi.algorithm.ahe.operators.optimize.ahe_agentic_mutator",
        "AHEAgenticMutator",
    ),
    (
        "optimize",
        "ahe_liteagent_mutator",
        "corsi.algorithm.ahe.operators.optimize.ahe_liteagent_mutator",
        "AHELiteAgentMutator",
    ),
    (
        "filter",
        "ahe_manifest_filter",
        "corsi.algorithm.ahe.operators.filter.ahe_manifest_filter",
        "AHEManifestFilter",
        True,
    ),
    ("gate", "ahe_attribution_gate", "corsi.algorithm.ahe.operators.gate.ahe_attribution_gate", "AHEAttributionGate"),
)
