# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve the algorithm checkpoint implementation for a method name."""

from importlib import import_module

from corsi.kernel.checkpoint.algorithm import JsonCheckpoint
from corsi.orchestration.registry import discover_algorithm_checkpoints

_MODULES = {
    "default": "corsi.orchestration.orchestrator.default_checkpoint",
    "multi_candidate": "corsi.orchestration.orchestrator.multi_candidate_checkpoint",
    "artifact_group": "corsi.orchestration.orchestrator.artifact_group_checkpoint",
    "tree_exploration": "corsi.orchestration.orchestrator.tree_exploration_checkpoint",
    **discover_algorithm_checkpoints(),
}


def checkpoint_for(method):
    module = _MODULES.get(method)
    if module is None:
        return JsonCheckpoint(method)
    return import_module(module).CHECKPOINT
