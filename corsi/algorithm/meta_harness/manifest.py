# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for meta_harness."""

ORCHESTRATORS = {
    "meta_harness": "corsi.algorithm.meta_harness.orchestrator",
}

CHECKPOINTS = {
    "meta_harness": "corsi.algorithm.meta_harness.checkpoint",
}

OPERATORS = (
    (
        "diagnose",
        "meta_harness_diagnose",
        "corsi.algorithm.meta_harness.operators.diagnose.meta_harness_diagnose",
        "MetaHarnessDiagnose",
    ),
    (
        "optimize",
        "meta_harness_agentic_proposer",
        "corsi.algorithm.meta_harness.operators.optimize.meta_harness_agentic_proposer",
        "MetaHarnessAgenticProposer",
    ),
)
