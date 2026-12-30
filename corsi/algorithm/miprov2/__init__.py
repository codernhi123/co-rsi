# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""MIPROv2 joint instruction and few-shot demonstration optimization for CO-RSI.

Paper:
    Optimizing Instructions and Demonstrations for Multi-Stage Language Model Programs
    (Krista Opsahl-Ong et al., EMNLP 2024, arXiv:2406.11695)

Reference repository:
    URL: https://github.com/stanfordnlp/dspy
    Version: commit ``2c90703aae625a5513fa5b9ca78b4c6fe75c7d58``
    Core reference files:
        - ``dspy/teleprompt/mipro_optimizer_v2.py``
        - ``dspy/propose/grounded_proposer.py``
        - ``dspy/propose/dataset_summary_generator.py``
        - ``dspy/teleprompt/utils.py``
        - ``dspy/propose/utils.py``
"""

from corsi.algorithm.miprov2.checkpoint import CHECKPOINT, MIPROv2Checkpoint
from corsi.algorithm.miprov2.orchestrator import MIPROv2Orchestrator, Orchestrator

__all__ = ["CHECKPOINT", "MIPROv2Checkpoint", "MIPROv2Orchestrator", "Orchestrator"]
