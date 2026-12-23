# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic benchmark experiment lifecycle hooks for validation, readiness, and reference preparation."""

from collections.abc import Callable
from dataclasses import dataclass

from corsi.adapters.benchmark.swebench.reference import (
    bind_reference,
    broker_readiness,
    prepare_reference,
    prepare_source,
    validate,
)


@dataclass(frozen=True)
class BenchmarkLifecycleHooks:
    validate_experiment: Callable[[dict], None]
    broker_readiness: Callable[[dict], list]
    needs_reference: Callable[[dict, bool, bool], bool]
    prepare_reference: Callable[..., object]


def _needs_trace_reference(config, prepare_only: bool, evaluate_only: bool) -> bool:
    if "trace_reference" not in config or evaluate_only:
        return False
    if prepare_only and "archive_env" not in config["trace_reference"]:
        raise ValueError("Use corsi run to prepare and evaluate the DSH reference")
    return True


def _prepare_and_bind_reference(
    root,
    source_config,
    plan,
    *,
    dataset_cache,
    offline,
    cancelled,
    load_experiment,
):
    source = prepare_source(
        root,
        source_config,
        dataset_cache=dataset_cache,
        offline=offline,
        cancelled=cancelled,
    )
    reference = prepare_reference(
        root,
        source_config,
        dataset_cache=dataset_cache,
        offline=offline,
        cancelled=cancelled,
        load_experiment=load_experiment,
    )
    bind_reference(plan, reference, cancelled=cancelled, source=source)
    return plan["checked_recipe"]


_REGISTERED_HOOKS = (
    BenchmarkLifecycleHooks(
        validate_experiment=validate,
        broker_readiness=broker_readiness,
        needs_reference=_needs_trace_reference,
        prepare_reference=_prepare_and_bind_reference,
    ),
)


def validate_benchmark_experiment(config):
    """Validate benchmark-specific experiment declarations across registered hooks."""
    for hook in _REGISTERED_HOOKS:
        hook.validate_experiment(config)


def benchmark_broker_readiness(config):
    """Collect benchmark-specific broker readiness checks across registered hooks."""
    checks = []
    for hook in _REGISTERED_HOOKS:
        checks.extend(hook.broker_readiness(config))
    return checks


def needs_benchmark_reference(config, *, prepare_only=False, evaluate_only=False):
    """Return whether a benchmark reference preparation stage is required for this run."""
    return any(hook.needs_reference(config, bool(prepare_only), bool(evaluate_only)) for hook in _REGISTERED_HOOKS)


def prepare_benchmark_reference(
    root,
    source_config,
    plan,
    *,
    dataset_cache,
    offline,
    cancelled,
    load_experiment,
):
    """Prepare and bind the benchmark reference for evolution runs that require one."""
    checked = plan["checked_recipe"]
    for hook in _REGISTERED_HOOKS:
        if hook.needs_reference(source_config, False, False):
            checked = hook.prepare_reference(
                root,
                source_config,
                plan,
                dataset_cache=dataset_cache,
                offline=offline,
                cancelled=cancelled,
                load_experiment=load_experiment,
            )
    return checked


__all__ = [
    "BenchmarkLifecycleHooks",
    "benchmark_broker_readiness",
    "needs_benchmark_reference",
    "prepare_benchmark_reference",
    "validate_benchmark_experiment",
]
