# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evo-Harness: Context-to-Harness Skill Compilation for Self-Evolving Agents.

Paper:
    Evo-Harness: Context-to-Harness Skill Compilation for Self-Evolving Agents
    (Wei et al., 2026, arXiv:2608.15071v2)

Reference repository:
    URL: https://github.com/A-EVO-Lab/a-evolve/tree/release/evo-harness
    Version: branch ``release/evo-harness``
    Core reference files:
        - ``evo_harness/tau_bench.py`` (propose + topic curator + general curator loop)
        - ``evo_harness/terminal_bench.py`` (fail/pass proposal prompts, trajectory signals & compression)
        - ``evo_harness/cl_bench.py`` (cross-context curation and skill selection)
        - ``agent_evolve/contract/workspace.py`` (SKILL.md YAML frontmatter workspace layout)
"""

from .config import PLAN, normalize_config, prepare, validate_scope
from .orchestrator import EvoHarnessOrchestrator, Orchestrator

__all__ = [
    "EvoHarnessOrchestrator",
    "Orchestrator",
    "PLAN",
    "normalize_config",
    "prepare",
    "validate_scope",
]
