# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Load and bind an orchestration implementation through its entry contract."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from importlib import import_module
from types import MappingProxyType

from corsi.substrate.configuration import ConfigurationError

from .context import OrchestrationContext


def reconcile_orchestrator_config(use, entry, raw_options, *, frozen=False):
    """Normalize orchestrator config and enforce retired seed keys for non-frozen runs."""
    try:
        options = entry.normalize_config(raw_options)
    except ConfigurationError as exc:
        raise ConfigurationError(
            "orchestrator.config" + ("." + exc.path if exc.path else ""),
            exc.reason,
        ) from None
    retires_seed = getattr(entry, "RETIRES_ORCHESTRATOR_SEED", False)
    if not frozen:
        if retires_seed and isinstance(raw_options, Mapping) and "seed" in raw_options:
            raise ConfigurationError(
                "orchestrator.config.seed",
                "Use loop.run_seed instead of orchestrator.config.seed",
            )
        if retires_seed and isinstance(options, dict) and options.get("seed") is None:
            options.pop("seed", None)
    return options


def load(use):
    from corsi.orchestration.orchestrator import BUILTINS

    module = BUILTINS.get(use)
    if use == "batch":
        raise ConfigurationError(
            "orchestrator.use",
            "The batch orchestrator was retired. Start a new multi_candidate or opro run, "
            "or resume the archived run with its original CO-RSI version.",
        )
    if module is None:
        raise ConfigurationError("orchestrator.use", "Unknown orchestrator")
    return import_module(module)


def required_training_splits(use):
    """Return the task splits needed for a search's evaluation plan."""
    return getattr(load(use), "required_training_splits", frozenset({"train", "val"}))


def operator_slots(use):
    """Return required configurable stages and method-owned bindings."""
    from corsi.contracts.models import Stage

    entry = load(use)
    configurable = getattr(entry, "configurable_operators", tuple(stage.value for stage in Stage))
    return tuple(configurable), deepcopy(getattr(entry, "fixed_operators", {}))


def configurable_bindings(use, operators):
    from corsi.contracts.models import Stage

    required, fixed = operator_slots(use)
    stages = {stage.value for stage in Stage}
    if not isinstance(operators, dict):
        raise ConfigurationError("orchestrator.operators", "Expected a mapping")
    for stage in operators:
        path = f"orchestrator.operators.{stage}"
        if stage in fixed:
            raise ConfigurationError(path, "Implementation is fixed by this orchestrator")
        if stage not in required:
            raise ConfigurationError(
                path,
                "Stage is not called by this orchestrator" if stage in stages else "Unknown field",
            )
    for stage in required:
        if stage not in operators:
            raise ConfigurationError(f"orchestrator.operators.{stage}", "Required by this orchestrator")
    return required, fixed


@dataclass(frozen=True)
class OrchestratorBinding:
    algorithm: object
    config: dict

    def run(self, runtime, root):
        ctx = OrchestrationContext(MappingProxyType(deepcopy(self.config)), runtime.operators, runtime, root)
        return self.algorithm.run(ctx)

    def recover(self, runtime, root):
        recover = getattr(self.algorithm, "recover", None)
        if recover is None:
            return False
        recover(OrchestrationContext(MappingProxyType(deepcopy(self.config)), runtime.operators, runtime, root))
        return True


def assemble(use, config):
    return OrchestratorBinding(load(use).Orchestrator(), deepcopy(config))
