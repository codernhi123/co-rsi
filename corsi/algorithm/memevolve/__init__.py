# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MemEvolve: Meta-Evolution of Agent Memory Systems for CO-RSI.

Reference paper:
    MemEvolve: Meta-Evolution of Agent Memory Systems (arXiv:2512.18746)
Reference repository:
    https://github.com/bingreeky/MemEvolve
    commit: 6035d5659d7a092dbfa6a87b1a32a3cee652ba54
Core reference files:
    - Flash-Searcher-main/MemEvolve/core/auto_evolver.py
    - Flash-Searcher-main/MemEvolve/core/memory_evolver.py
    - Flash-Searcher-main/MemEvolve/phases/phase_analyzer.py
    - Flash-Searcher-main/MemEvolve/phases/phase_generator.py
    - Flash-Searcher-main/MemEvolve/phases/phase_validator.py
    - Flash-Searcher-main/MemEvolve/prompts/analysis_prompt.yaml
    - Flash-Searcher-main/MemEvolve/prompts/generation_prompt.yaml
    - Flash-Searcher-main/EvolveLab/base_memory.py
    - Flash-Searcher-main/EvolveLab/memory_types.py
"""

from corsi.algorithm.memevolve.checkpoint import CHECKPOINT, MemEvolveCheckpoint
from corsi.algorithm.memevolve.orchestrator import MemEvolveOrchestrator, Orchestrator

__all__ = [
    "CHECKPOINT",
    "MemEvolveCheckpoint",
    "MemEvolveOrchestrator",
    "Orchestrator",
]
