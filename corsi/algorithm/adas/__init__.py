# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ADAS (Automated Design of Agentic Systems — Meta Agent Search) algorithm package.

Paper:
    Automated Design of Agentic Systems
    (Shengran Hu, Cong Lu, Jeff Clune, ICLR 2025, arXiv:2408.08435v2)

Reference repository:
    URL: https://github.com/ShengranHu/ADAS
    Version: commit ``2702bee8fefda42255efc5be9f60e3bd3db96ae4`` (Apache-2.0)
    Core reference files:
        - ``_mgsm/search.py``, ``_drop/search.py``, ``_mmlu/search.py``, ``_gpqa/search.py``, ``_arc/search.py``
        - ``_mgsm/mgsm_prompt.py``, ``_drop/drop_prompt.py``, ``_mmlu/mmlu_prompt.py``, ``_arc/arc_prompt.py``
        - ``_mgsm/utils.py``
"""

from corsi.algorithm.adas.config import PLAN, normalize_config, prepare, validate_loop
from corsi.algorithm.adas.orchestrator import ADASOrchestrator, Orchestrator

__all__ = ["ADASOrchestrator", "Orchestrator", "PLAN", "normalize_config", "prepare", "validate_loop"]
