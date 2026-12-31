# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Method contracts, terminal ending classifications, and pure projection helpers."""

from collections.abc import Mapping
from copy import deepcopy

NORMAL_ENDINGS = {
    "gepa": ("epoch_limit", "metric_budget", "attempt_limit"),
    "ace": ("stream_finished",),
    "ahe": ("max_steps", "target_score"),
    "skillopt": ("stream_finished",),
    "skilladam": ("stream_finished", "early_stop_consecutive_failures"),
    "memevolve": ("stream_finished",),
    "dynamic_cheatsheet": ("stream_finished",),
    "evo_harness": ("stream_finished",),
    "dgm": ("max_generation",),
    "hyperagents": ("max_generation",),
    "meta_harness": ("max_iterations",),
    "hgm": ("hgm_evaluation_budget", "hgm_frontier_exhausted"),
    "arbor": ("max_cycles", "coordinator_stop", "convergence_stop", "frontier_exhausted"),
    "evoprompt": ("max_generations",),
    "adas": ("max_generations",),
    "darwinx": ("total_steps", "pool_exhausted"),
    "modular_rsi": ("modular_evolution_completed",),
    "autosaddler": ("max_iterations", "max_rollouts"),
    "harness2": ("stream_finished", "attempt_limit"),
    "wallace": ("wallace_search_done",),
    "textgrad": ("max_epochs", "attempt_limit"),
    "miprov2": ("max_trials", "attempt_limit"),
}

METHOD_FLOWS = {
    "gepa": "population",
    "ace": "ace",
    "ahe": "ahe",
    "opro": "opro",
    "skillopt": "skillopt",
    "skilladam": "skilladam",
    "memevolve": "memevolve",
    "dynamic_cheatsheet": "dynamic_cheatsheet",
    "evo_harness": "evo_harness",
    "dgm": "dgm",
    "hyperagents": "hyperagents",
    "meta_harness": "meta_harness",
    "arbor": "arbor",
    "evoprompt": "evoprompt",
    "adas": "adas",
    "darwinx": "darwinx",
    "modular_rsi": "modular_rsi",
    "autosaddler": "autosaddler",
    "harness2": "harness2",
    "wallace": "wallace",
    "textgrad": "textgrad",
    "miprov2": "miprov2",
}
FLOW_STRATEGIES = {flow: strategy for strategy, flow in METHOD_FLOWS.items()}
METHODS = frozenset(METHOD_FLOWS)

_COMPONENT_RCA_DIAGNOSE = frozenset(
    {
        ("corsi.orchestration.operator.diagnose.component_rca", "ComponentDiagnose"),
        ("corsi.algorithm.ahe.swebench.operators.diagnose.trace_comparison", "TraceComparisonDiagnose"),
        ("corsi.algorithm.ahe.swebench.operators.diagnose.paired_component_rca", "PairedComponentRCA"),
    }
)
_COMPONENT_RCA_OPTIMIZE = frozenset(
    {
        ("corsi.orchestration.operator.optimize.component_rca", "ComponentOptimize"),
    }
)

SOURCE_BACKENDS = frozenset(("codex-source", "jiuwenswarm-source", "dsh-source", "pi-source"))
LEGACY_SOURCE_ROOT = "project"


def current_source_path(path, backend):
    """Map a frozen source path at the boundary to a new candidate tree."""
    prefix = LEGACY_SOURCE_ROOT + "/"
    if backend in SOURCE_BACKENDS and path.startswith(prefix):
        return f"{backend.removesuffix('-source')}/{path.removeprefix(prefix)}"
    return path


def is_liteagent_editor(binding):
    """Return True if an optimize operator binding refers to AHE's LiteAgent mutator."""
    return binding.get("use") == "ahe_liteagent_mutator" or (
        binding.get("module"),
        binding.get("name"),
    ) == ("corsi.algorithm.ahe.operators.optimize.ahe_liteagent_mutator", "AHELiteAgentMutator")


def is_wallace_proposer(binding):
    """Return True if an optimize operator binding refers to Wallace's agent proposer."""
    return binding.get("use") == "wallace_agent_proposer" or (
        binding.get("module"),
        binding.get("name"),
    ) == ("corsi.algorithm.wallace.operators.optimize.wallace_proposer", "WallaceAgentProposer")


def infer_strategy(orchestrator):
    """Infer the effective evolution strategy from a normalized orchestrator block."""
    if not isinstance(orchestrator, Mapping):
        return None
    if orchestrator.get("module"):
        return None
    use = orchestrator.get("use", "default")
    if use == "evaluation":
        return None
    if use in FLOW_STRATEGIES:
        return FLOW_STRATEGIES[use]
    if use != "default":
        return None
    operators = orchestrator.get("operators")
    if not isinstance(operators, Mapping):
        return "bounded_patch"
    diagnose = operators.get("diagnose") or {}
    optimize = operators.get("optimize") or {}
    if isinstance(optimize, Mapping) and is_liteagent_editor(optimize):
        return "ahe"
    if (diagnose.get("module"), diagnose.get("name")) in _COMPONENT_RCA_DIAGNOSE or (
        optimize.get("module"),
        optimize.get("name"),
    ) in _COMPONENT_RCA_OPTIMIZE:
        return "component_rca"
    return "bounded_patch"


def _external_normal_endings(config=None, recipe=None):
    endings = []
    for container in (recipe, config):
        if not isinstance(container, Mapping):
            continue
        flat = container.get("orchestrator_normal_endings")
        if isinstance(flat, (list, tuple)):
            endings.extend(item for item in flat if isinstance(item, str) and item)
        orch = container.get("orchestrator")
        if isinstance(orch, Mapping):
            declared = orch.get("normal_endings")
            if isinstance(declared, (list, tuple)):
                endings.extend(item for item in declared if isinstance(item, str) and item)
    return tuple(endings)


def completed(report, config=None, *, recipe=None):
    if not report or report.get("complete_read") is False or not report.get("selected_version"):
        return False
    reason = report.get("reason")
    if reason in ("attempt_limit", "evaluation_only", "delivery_limit"):
        return True
    if reason in _external_normal_endings(config, recipe):
        return True
    method = (config or {}).get("method")
    if not method and isinstance(config, dict):
        method = infer_strategy(config.get("orchestrator"))
    if recipe:
        flow = recipe.get("orchestrator", {})
        if isinstance(flow, Mapping):
            use = flow.get("use")
            if use is not None:
                method = {**FLOW_STRATEGIES, "hgm": "hgm", "batch": "opro"}.get(use, method)
    return reason in NORMAL_ENDINGS.get(method, ())


def audit_eligible(report, config=None, *, recipe=None):
    if completed(report, config, recipe=recipe):
        return True
    return bool(
        report
        and report.get("complete_read") is not False
        and report.get("selected_version")
        and report.get("reason") == "deadline"
    )


def recipe_method(flow):
    """Identify the built-in method behind a committed Recipe orchestrator."""
    return {**FLOW_STRATEGIES, "hgm": "hgm", "batch": "opro"}.get(flow)


def skips_initial_test_audit(report, config, *, root_id=None):
    """Apply the Experiment's automatic Test policy to the selected snapshot."""
    if not report or not config.get("loop", {}).get("max_attempts"):
        return False
    if config.get("audit_initial_version") is not False:
        return False
    initial = root_id if root_id is not None else report.get("root_id")
    return initial is not None and report.get("selected_version") == initial and audit_eligible(report, config)


def effective_experiment_config(config, operation):
    """Project a complete source configuration onto its recorded operation."""
    if operation != "evaluate" or config["loop"]["max_attempts"] == 0:
        return config
    effective = deepcopy(config)
    effective.pop("scope", None)
    effective.pop("trace_reference", None)
    effective["worker"] = {}
    effective["orchestrator"] = dict(use="evaluation", config={}, operators={})
    effective["loop"]["max_attempts"] = 0
    for field in ("candidate_train", "stage_overrides"):
        effective["loop"].pop(field, None)
    return effective


def target_reference(reference):
    pair = reference["module"], reference["name"]
    if pair in {
        ("corsi.adapters.targets.local", "LocalTarget"),
        ("corsi.adapters.target.agent", "AgentTarget"),
    }:
        return "corsi.adapters.target.local", "LocalTarget"
    return pair


def worker_display_name(backend, worker_cfg=None, *, operators=None):
    """Return the human-readable worker label for read-only report projections."""
    options = worker_cfg or {}
    if options.get("kind") == "llm":
        return "LLM"
    optimize = (operators or {}).get("optimize", {})
    if isinstance(optimize, Mapping) and is_liteagent_editor(optimize):
        return options.get("backend", "liteagent")
    return options.get("backend", backend)


__all__ = [
    "FLOW_STRATEGIES",
    "LEGACY_SOURCE_ROOT",
    "METHODS",
    "METHOD_FLOWS",
    "NORMAL_ENDINGS",
    "SOURCE_BACKENDS",
    "audit_eligible",
    "completed",
    "current_source_path",
    "effective_experiment_config",
    "infer_strategy",
    "is_liteagent_editor",
    "recipe_method",
    "skips_initial_test_audit",
    "target_reference",
    "worker_display_name",
]
