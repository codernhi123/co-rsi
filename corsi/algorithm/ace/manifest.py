# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Static operator and orchestrator manifest for ace."""

ORCHESTRATORS = {
    "ace": "corsi.algorithm.ace.orchestrator",
}

CHECKPOINTS = {
    "ace": "corsi.algorithm.ace.checkpoint",
}

OPERATORS = (
    (
        "select",
        "ace_current_selector",
        "corsi.algorithm.ace.operators.select.ace_current_selector",
        "ACECurrentSelector",
    ),
    (
        "rollout",
        "ace_task_stream_sampler",
        "corsi.algorithm.ace.operators.rollout.ace_task_stream_sampler",
        "ACETaskStreamSampler",
    ),
    (
        "diagnose",
        "ace_reflection",
        "corsi.algorithm.ace.operators.diagnose.ace_reflection_diagnoser",
        "ACEReflectionDiagnoser",
    ),
    (
        "diagnose",
        "ace_playbook_reflector",
        "corsi.algorithm.ace.operators.diagnose.ace_playbook_reflector",
        "ACEPlaybookReflector",
    ),
    ("optimize", "ace_playbook", "corsi.algorithm.ace.operators.optimize.ace_playbook_mutator", "ACEPlaybookMutator"),
    (
        "optimize",
        "ace_playbook_updater",
        "corsi.algorithm.ace.operators.optimize.ace_playbook_updater",
        "ACEPlaybookUpdater",
    ),
    ("filter", "ace_playbook_guard", "corsi.algorithm.ace.operators.filter.ace_playbook_guard", "ACEPlaybookGuard"),
)
