# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harness^2: Recursive Agent Harnessing for an Open World.

Paper:
    HARNESS^2: Recursive Agent Harnessing for an Open World
    (Ruiyao Xu, Yanfei Chen, Zhongying CuiZhu, Bhavana Dalvi Mishra, Yifei Ming,
    Han Yu, Rujun Han, Chen-Yu Lee, and Tomas Pfister; Northwestern University &
    Google Cloud AI Research, 2026, arXiv:2610.14224v1)

Reference repository:
    URL: https://github.com/google-research/harness2
    Version: branch ``main`` (commit ``6868817``)
    Core reference files:
        - ``harness2/core/recursion.py`` (parallel & sequential task-level recursion, stage retry/fallback)
        - ``harness2/core/prompts.py`` (INV/DOM editor, parallel/sequential composer, blind selector, reflector prompts)
        - ``harness2/core/selection.py`` (deterministic anonymization, blind selection, experience reflection)
        - ``harness2/core/library.py`` (per-domain improvement library R_t, EXPERIENCE.md & INDEX.md)
        - ``harness2/core/tree.py`` (editable harness surface validation, autotrigger, diff & line-Jaccard diversity)
        - ``harness2/core/context.py`` (answer-free evidence construction & grader-verdict tripwire)
        - ``harness2/core/schedule.py`` (deterministic per-domain stream ordering & task orchestration)
"""

from library.algorithms.harness2.config import normalize_config, prepare, validate_loop
from library.algorithms.harness2.orchestrator import Harness2Orchestrator, Orchestrator

__all__ = [
    "Harness2Orchestrator",
    "Orchestrator",
    "normalize_config",
    "prepare",
    "validate_loop",
]
