# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""ModularRSI: Modular and Generalizable Recursive Harness Self-Improvement.

Paper:
    ModularRSI: Modular and Generalizable Recursive Harness Self-Improvement
    (Siwei Wu, Jincheng Ren, Yizhi Li, ..., Chenghua Lin, 2026, arXiv:2609.14857v1)

Reference repository:
    URL: https://github.com/IQuestLab/ModularRSI
    Commit: ed1e545bc60f050b404474e51ee18021777a0e23
    Core reference files:
        - ``src/harbor/agents/terminus_2_modular/self_evo/phase0.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/online_evo.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/router.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/routing.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/backlog.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/proposals.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/clustering.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/portfolio.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/two_lane.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/dual_implement.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/promotion.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/rebase.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/review_verdict.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/smoke_tests.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/confirm.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/editor_memory.py``
        - ``src/harbor/agents/terminus_2_modular/self_evo/trajectory_analysis.py``
"""

from corsi.algorithm.modular_rsi.config import normalize_config, prepare, validate_loop
from corsi.algorithm.modular_rsi.orchestrator import ModularRSIOrchestrator, Orchestrator

__all__ = ["ModularRSIOrchestrator", "Orchestrator", "normalize_config", "prepare", "validate_loop"]
