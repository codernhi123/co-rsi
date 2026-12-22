# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve the algorithm checkpoint implementation for a method name."""

from importlib import import_module

from corsi.checkpoint.algorithm import JsonCheckpoint

_MODULES = {
    "default": "library.common.orchestrators.default_checkpoint",
    "multi_candidate": "library.common.orchestrators.multi_candidate_checkpoint",
    "artifact_group": "library.common.orchestrators.artifact_group_checkpoint",
    "tree_exploration": "library.common.orchestrators.tree_exploration_checkpoint",
    "population": "library.algorithms.gepa.checkpoint",
    "ace": "library.algorithms.ace.checkpoint",
    "ahe": "library.algorithms.ahe.checkpoint",
    "opro": "library.algorithms.opro.checkpoint",
    "rrsi": "library.algorithms.rrsi.checkpoint",
    "skillopt": "library.algorithms.skillopt.checkpoint",
    "skilladam": "library.algorithms.skilladam.checkpoint",
    "memevolve": "library.algorithms.memevolve.checkpoint",
    "dgm": "library.algorithms.dgm.checkpoint",
    "hyperagents": "library.algorithms.hyperagents.checkpoint",
    "meta_harness": "library.algorithms.meta_harness.checkpoint",
    "evo_harness": "library.algorithms.evo_harness.checkpoint",
    "arbor": "library.algorithms.arbor.checkpoint",
    "evoprompt": "library.algorithms.evoprompt.checkpoint",
    "adas": "library.algorithms.adas.checkpoint",
    "modular_rsi": "library.algorithms.modular_rsi.checkpoint",
    "darwinx": "library.algorithms.darwinx.checkpoint",
    "autosaddler": "library.algorithms.autosaddler.checkpoint",
    "harness2": "library.algorithms.harness2.checkpoint",
}


def checkpoint_for(method):
    module = _MODULES.get(method)
    if module is None:
        return JsonCheckpoint(method)
    return import_module(module).CHECKPOINT
