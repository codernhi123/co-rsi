# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dynamic Cheatsheet (DC-Cumulative offline adaptation) for CO-RSI.

Paper:
    Dynamic Cheatsheet: Test-Time Learning with Adaptive Memory
    (Mirac Suzgun et al., 2025, arXiv:2504.07952)

Reference repository:
    URL: https://github.com/suzgunmirac/dynamic-cheatsheet
    Version: commit ``5cfe3c37e8e52b1d858d0f3df46e7f17c50991b9``
    Core reference files:
        - ``dynamic_cheatsheet/language_model.py`` (``DynamicCheatsheet_Cumulative``)
        - ``dynamic_cheatsheet/utils/extractor.py`` (``extract_cheatsheet``)
        - ``prompts/curator_prompt_for_dc_cumulative.txt``
        - ``prompts/generator_prompt.txt``
        - ``run_benchmark.py``
"""

from corsi.algorithm.dynamic_cheatsheet.checkpoint import CHECKPOINT, DynamicCheatsheetCheckpoint
from corsi.algorithm.dynamic_cheatsheet.orchestrator import DynamicCheatsheetOrchestrator, Orchestrator

__all__ = ["CHECKPOINT", "DynamicCheatsheetCheckpoint", "DynamicCheatsheetOrchestrator", "Orchestrator"]
