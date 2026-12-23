# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DarwinX: Evolving Agent Harnesses Through Natural Selection.

Paper:
    DarwinX: Evolving Agent Harnesses Through Natural Selection
    (Yifan Zhang, Yutong Dai, Juntao Tan, Luyu Yang, Rishi Mullur, Thai Hoang,
    Zhiyuan Hu, James Zhu, Phil Mui, Silvio Savarese, Ran Xu, Zeyuan Chen,
    2026, arXiv:2608.07545v1)

Reference repository:
    URL: https://github.com/SalesforceAIResearch/Beagle
    Version: v0.0.2 (commit 73e112f892aefe6226e4ee7723f23ae849eeb13f, 2026-09-17, Apache-2.0)
    Core reference files:
        - ``beagle/algorithms/darwinx/config.py``
        - ``beagle/algorithms/darwinx/algorithm.py``
        - ``beagle/algorithms/darwinx/_launch.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/parent_selection.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/preserve_extend.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/pool.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/pipeline.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/reasoned_verdict.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/merge_selection.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/merge_pipeline.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/generalization.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/harness_complexity.py``
        - ``beagle/algorithms/darwinx/vendor/evolve/self_contrast.py``
        - ``beagle/algorithms/darwinx/vendor/gate/anti_cheat.py``
        - ``beagle/algorithms/darwinx/vendor/gate/long_term_memory.py``
        - ``beagle/algorithms/darwinx/vendor/dx_trace/failure_mode.py``
"""

from corsi.algorithm.darwinx.config import normalize_config, prepare, validate_loop
from corsi.algorithm.darwinx.orchestrator import DarwinXOrchestrator, Orchestrator

__all__ = ["DarwinXOrchestrator", "Orchestrator", "normalize_config", "prepare", "validate_loop"]
