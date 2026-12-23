# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for gepa."""

ORCHESTRATORS = {
    "population": "corsi.algorithm.gepa.orchestrator",
}

CHECKPOINTS = {
    "population": "corsi.algorithm.gepa.checkpoint",
}

OPERATORS = (
    (
        "select",
        "gepa_pareto_selector",
        "corsi.algorithm.gepa.operators.select.gepa_pareto_selector",
        "GEPAParetoSelector",
    ),
    (
        "rollout",
        "gepa_minibatch_sampler",
        "corsi.algorithm.gepa.operators.rollout.gepa_minibatch_sampler",
        "GEPAMinibatchSampler",
    ),
    (
        "diagnose",
        "gepa_reflection",
        "corsi.algorithm.gepa.operators.diagnose.gepa_reflection_diagnoser",
        "GEPAReflectionDiagnoser",
    ),
    (
        "optimize",
        "gepa_instruction",
        "corsi.algorithm.gepa.operators.optimize.gepa_instruction_mutator",
        "GEPAInstructionMutator",
    ),
    (
        "filter",
        "gepa_minibatch_guard",
        "corsi.algorithm.gepa.operators.filter.gepa_minibatch_guard",
        "GEPAMinibatchGuard",
    ),
    (
        "gate",
        "population_admission_gate",
        "corsi.algorithm.gepa.operators.gate.population_admission_gate",
        "PopulationAdmissionGate",
    ),
)
