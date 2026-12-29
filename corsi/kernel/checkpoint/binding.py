# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve the algorithm checkpoint implementation for a method name or orchestrator ref."""

import logging
from importlib import import_module

from corsi.contracts.recipe import orchestrator_ref
from corsi.kernel.checkpoint.algorithm import JsonCheckpoint
from corsi.orchestration.registry import discover_algorithm_checkpoints
from corsi.substrate.configuration import ConfigurationError

logger = logging.getLogger(__name__)

_MODULES = {
    "default": "corsi.orchestration.orchestrator.default_checkpoint",
    "multi_candidate": "corsi.orchestration.orchestrator.multi_candidate_checkpoint",
    "artifact_group": "corsi.orchestration.orchestrator.artifact_group_checkpoint",
    "tree_exploration": "corsi.orchestration.orchestrator.tree_exploration_checkpoint",
    **discover_algorithm_checkpoints(),
}


def checkpoint_for(method, *, allow_fallback=False):
    ref = orchestrator_ref(method)
    if ref.is_external:
        try:
            from corsi.orchestration.assembly import load

            declared = getattr(load(ref), "checkpoint", None)
            if declared is not None:
                return declared
        except (ImportError, ConfigurationError, OSError) as exc:
            if not allow_fallback:
                raise
            logger.warning("Falling back to JsonCheckpoint for %s: %s", ref.key, exc)
        return JsonCheckpoint(ref.key)
    module = _MODULES.get(ref.use)
    if module is None:
        return JsonCheckpoint(ref.use)
    return import_module(module).CHECKPOINT
