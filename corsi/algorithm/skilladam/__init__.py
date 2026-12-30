# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SkillAdam adaptive skill evolution algorithm for CO-RSI.

Paper:
    SkillAdam: Adaptive Skill Optimization via Variance-Driven Edit Budgets and Momentum
    (arXiv:2609.08944)

Reference repository:
    URL: https://github.com/ruc-datalab/SkillAdam
    Version: commit ``b6c9640f7a9e0d5e3a500c25bc4e6369eeca78f1``
    Core reference files:
        - ``skilladam/methods/skilladam.py``
        - ``skilladam/methods/skilladam_prompts.py``
        - ``skilladam/core/feedback_loop.py``
        - ``skilladam/core/edit_budget.py``
        - ``skilladam/core/momentum.py``
        - ``skilladam/core/diff_apply.py``
        - ``skilladam/core/stage0.py``
        - ``skilladam/core/trajectory_condenser.py``
        - ``skilladam/core/prompts/iteration_system_prompt.md``
        - ``skilladam/core/prompts/momentum_update_system.md``
        - ``skilladam/core/prompts/stage0_system_prompt.md``
        - ``skilladam/core/prompts/skill_writing_policy.md``
"""

from corsi.algorithm.skilladam.checkpoint import CHECKPOINT, SkillAdamCheckpoint
from corsi.algorithm.skilladam.orchestrator import Orchestrator, SkillAdamOrchestrator

__all__ = ["CHECKPOINT", "Orchestrator", "SkillAdamCheckpoint", "SkillAdamOrchestrator"]
