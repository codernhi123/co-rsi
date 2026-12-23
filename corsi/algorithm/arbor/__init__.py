# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Arbor — Hypothesis-Tree Refinement (HTR) autonomous research algorithm for CO-RSI.

Paper:
    Toward Generalist Autonomous Research via Hypothesis-Tree Refinement
    (Jiajie Jin, Yuyang Hu, ..., Zhicheng Dou, 2026, arXiv:2606.11926v1)

Reference repository:
    URL: https://github.com/RUC-NLPIR/Arbor
    Version: v0.1.0 (local snapshot synced through 2026-06-30 release notes)
    Core reference files:
        - ``src/coordinator/idea_tree.py`` (IdeaTree / Node data model, constraints & compact views)
        - ``src/coordinator/convergence.py`` (ConvergenceDetector plateau & parent exhaustion logic)
        - ``src/coordinator/prompts.py`` (Coordinator system prompt, Arbor cycle protocol, IDEATE modes)
        - ``src/coordinator/tools/tree_ops.py`` (Tree mutations & bottom-up ``propagate_insights``)
        - ``src/coordinator/tools/executor_run.py`` (Executor dispatch, cycle budget, outcome status)
        - ``src/coordinator/tools/executor_io.py`` (Ancestor insights, executor prompt, report parsing)
        - ``src/coordinator/tools/git_ops.py`` (Held-out merge gate verification & promotion rules)
        - ``src/executor/prompts.py`` (Hypothesis-bound Executor instructions)
        - ``src/skills/idea_drafting.md`` (Stage A-E structured idea-drafting skill)
        - ``src/skills/first_principles_probe.md`` (Q1-Q4 first-principles diagnostic probe)
"""

from corsi.algorithm.arbor.config import normalize_config, prepare, validate_loop
from corsi.algorithm.arbor.orchestrator import ArborOrchestrator, Orchestrator

__all__ = [
    "ArborOrchestrator",
    "Orchestrator",
    "normalize_config",
    "prepare",
    "validate_loop",
]
