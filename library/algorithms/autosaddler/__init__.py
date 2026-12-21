# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AutoSaddler: Automatic Harness Optimization with Durable Updates from Agent Execution Traces.

Paper:
    AutoSaddler: Automatic Harness Optimization with Durable Updates from Agent Execution Traces
    (Sungho Park, Wonjoong Kim, Rongyuan Tan, Jue Zhang, Wook-Shin Han, Pengfei Gao,
    Chanyoung Park, Yongqiang Yao, Rao Fu, Elsie Nallipogu, Qingwei Lin, Saravan Rajmohan,
    Dongmei Zhang; POSTECH / KAIST / SUSTech / Microsoft; NeurIPS 2026; arXiv:2608.23041v1)

Reference repository:
    URL: https://github.com/microsoft/AutoSaddler (MIT License)
    Commit: bb0217ae9743e5e1bc3428458fd2d75be3f67894 (main)
    Core reference files:
        - ``src/autosaddler/v2/core/engine.py``
        - ``src/autosaddler/v2/core/policies.py``
        - ``src/autosaddler/v2/core/domain.py``
        - ``src/autosaddler/v2/core/run_state.py``
        - ``src/autosaddler/v2/harness/component_map.py``
        - ``src/autosaddler/v2/harness/git.py``
        - ``src/autosaddler/v2/prompting/history.py``
        - ``src/autosaddler/v2/prompting/methodology/system/optimizer-invariants.md``
        - ``src/autosaddler/v2/prompting/methodology/prompts/{evolve,diagnose,reflect}-method.md``
        - ``src/autosaddler/v2/prompting/methodology/skills/`` (``history-analysis``, ``causal-diagnosis``,
          ``verification-baseline``)
        - ``src/autosaddler/v2/plugins/meta_are/prompt_pack.py``
        - ``src/autosaddler/v2/plugins/meta_are/verification.py``
"""

from library.algorithms.autosaddler.config import normalize_config, prepare
from library.algorithms.autosaddler.orchestrator import AutoSaddlerOrchestrator, Orchestrator

__all__ = ["AutoSaddlerOrchestrator", "Orchestrator", "normalize_config", "prepare"]
