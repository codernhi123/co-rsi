# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""EvoPrompt evolutionary discrete prompt optimization package for CO-RSI.

Paper:
    Connecting Large Language Models with Evolutionary Algorithms Yields Powerful Prompt Optimizers
    (Qingyan Guo et al., ICLR 2024, arXiv:2309.08532v3)

Reference repository:
    URL: https://github.com/beeevita/EvoPrompt
    Version: commit ``94caff336555df99acc5c338c7930c40cc550ad9`` (``main``)
    Core reference files:
        - ``evoluter.py`` (Evoluter, GAEvoluter, DEEvoluter)
        - ``evolution.py`` (ga_evo, de_evo)
        - ``args.py`` (hyperparameter defaults and flags)
        - ``utils.py`` (get_final_prompt, k_init_pop)
        - ``llm_client.py`` (paraphrase, llm_query)
        - ``data/template_de.py`` (DE v1/v2/v3 templates)
        - ``data/template_ga.py`` (GA crossover+mutation templates)
        - ``BBH/evoluter.py`` (BBH evolutionary loop)
"""

from corsi.algorithm.evoprompt.config import normalize_config, prepare, validate_loop
from corsi.algorithm.evoprompt.orchestrator import EvoPromptOrchestrator, Orchestrator

__all__ = ["EvoPromptOrchestrator", "Orchestrator", "normalize_config", "prepare", "validate_loop"]
