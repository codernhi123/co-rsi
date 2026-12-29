# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Built-in orchestration entry points; policies live beside their algorithms."""

from corsi.orchestration.registry import discover_algorithm_orchestrators

BUILTINS = {
    "composite": "corsi.orchestration.orchestrator.composite",
    "evaluation": "corsi.orchestration.orchestrator.evaluation",
    "default": "corsi.orchestration.orchestrator.default",
    "pipeline": "corsi.orchestration.orchestrator.pipeline",
    "tree_exploration": "corsi.orchestration.orchestrator.tree_exploration",
    "artifact_group": "corsi.orchestration.orchestrator.artifact_group",
    "multi_candidate": "corsi.orchestration.orchestrator.multi_candidate",
    "six_stage": "corsi.orchestration.orchestrator.six_stage",
    **discover_algorithm_orchestrators(),
}


def legacy_flow(*, multi_candidate=None, population=None, ace=None, ahe=None):
    """Keep direct Kernel callers compatible while Recipe uses one entry point."""
    available = dict(multi_candidate=multi_candidate, population=population, ace=ace, ahe=ahe)
    modes = {key: value for key, value in available.items() if value is not None}
    if len(modes) > 1:
        raise ValueError("Conflicting orchestration algorithms")
    use, config = next(iter(modes.items()), ("default", {}))
    return dict(use=use, config=config)
