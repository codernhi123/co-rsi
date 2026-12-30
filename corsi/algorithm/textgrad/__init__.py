# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""TextGrad: Automatic "Differentiation" via Text for CO-RSI.

Paper:
    TextGrad: Automatic "Differentiation" via Text
    (Yuksekgonul et al., Nature 2025, arXiv:2406.07496)

Reference repository:
    URL: https://github.com/zou-group/textgrad
    Version: commit ``75e912e210864b61999781778cdf756d4468120f`` (2025-07-25)
    Core reference files:
        - ``evaluation/prompt_optimization.py``
        - ``textgrad/autograd/llm_ops.py``
        - ``textgrad/autograd/llm_backward_prompts.py``
        - ``textgrad/autograd/string_based_ops.py``
        - ``textgrad/autograd/algebra.py``
        - ``textgrad/autograd/reduce_prompts.py``
        - ``textgrad/optimizer/optimizer.py``
        - ``textgrad/optimizer/optimizer_prompts.py``
"""

from corsi.algorithm.textgrad.config import PLAN, normalize_config, prepare
from corsi.algorithm.textgrad.orchestrator import Orchestrator, TextGradOrchestrator

__all__ = ["Orchestrator", "PLAN", "TextGradOrchestrator", "normalize_config", "prepare"]
