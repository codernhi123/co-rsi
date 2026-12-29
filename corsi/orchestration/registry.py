# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Orchestration built-in operator discovery and algorithm manifest loader."""

import ast
from functools import cache
from pathlib import Path

from corsi.contracts.registry import OperatorEntry, OperatorRegistry, RegistryError

_BUILTIN_ORCHESTRATION_PREFIXED = (
    ("select", "pareto_selector", "ParetoSelector"),
    ("rollout", "cached_failure_sampler", "CachedFailureSampler"),
    ("diagnose", "structured_rca_diagnoser", "StructuredRCADiagnoser"),
    ("diagnose", "hybrid_coplay_diagnose", "HybridCoPlayDiagnoser"),
    ("optimize", "targeted_component_mutator", "TargetedComponentMutator"),
    ("filter", "novelty_and_minibatch_guard", "NoveltyAndMinibatchGuard"),
    ("gate", "retention_cost_gate", "RetentionCostGate"),
    ("gate", "hybrid_coplay_gate", "HybridCoPlayGate"),
    ("select", "greedy_best", "GreedyBest"),
    ("select", "agent_tree_selector", "AgentTreeSelector"),
    ("rollout", "full_or_random_sampler", "FullOrRandomSampler"),
    ("diagnose", "raw_passthrough", "RawPassthrough"),
    ("optimize", "direct_llm_patch", "DirectLLMPatch"),
    ("optimize", "meta_prompt_repair", "MetaPromptRepair"),
    ("optimize", "agentic_mutator", "AgenticMutator"),
    ("optimize", "native_agent", "NativeOptimize"),
    ("filter", "harness_policy_guard", "HarnessPolicyGuard"),
    ("filter", "resource_guard", "ResourceGuard"),
    ("gate", "noise_tolerant_gate", "NoiseTolerantGate"),
    ("gate", "simple_hillclimb_gate", "SimpleHillclimbGate"),
    ("select", "latest_accepted", "LatestAccepted"),
)

_BUILTIN_ORCHESTRATION_EXPLICIT = (
    (
        "select",
        "batch_function_selector",
        "corsi.orchestration.operator.select.batch_function",
        "BatchFunctionSelector",
    ),
    (
        "optimize",
        "artifact_single_patch",
        "corsi.orchestration.operator.optimize.artifact_single",
        "ArtifactSinglePatch",
    ),
    (
        "optimize",
        "artifact_single_agent",
        "corsi.orchestration.operator.optimize.artifact_single",
        "ArtifactSingleAgent",
    ),
    ("filter", "task_function_filter", "corsi.orchestration.operator.filter.task_function", "TaskFunctionFilter"),
    ("gate", "task_function_gate", "corsi.orchestration.operator.gate.task_function", "TaskFunctionGate"),
    ("gate", "group_lexicographic", "corsi.orchestration.operator.gate.group_lexicographic", "GroupLexicographic"),
    ("diagnose", "artifact_diagnoser", "corsi.orchestration.operator.diagnose.artifact", "ArtifactDiagnoser"),
    (
        "diagnose",
        "artifact_agent_diagnoser",
        "corsi.orchestration.operator.diagnose.artifact",
        "ArtifactAgentDiagnoser",
    ),
    (
        "diagnose",
        "artifact_joint_agent_diagnoser",
        "corsi.orchestration.operator.diagnose.joint_artifact",
        "JointArtifactAgentDiagnoser",
    ),
    ("optimize", "artifact_patch", "corsi.orchestration.operator.optimize.artifact", "ArtifactPatch"),
    ("optimize", "artifact_agent", "corsi.orchestration.operator.optimize.artifact", "ArtifactAgent"),
    ("experience", "model_summary", "corsi.orchestration.experience.summary", "ModelExperience"),
    ("experience", "facts_only", "corsi.orchestration.experience.summary", "FactsOnlyExperience"),
)


def _extract_manifest_constants(
    manifest_path: Path,
) -> tuple[dict[str, str], dict[str, str], tuple[tuple, ...], tuple[tuple, ...]]:
    tree = ast.parse(manifest_path.read_text(encoding="utf-8"), filename=str(manifest_path))
    values = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in ("ORCHESTRATORS", "CHECKPOINTS", "OPERATORS", "READONLY_ROLES"):
                values[name] = ast.literal_eval(node.value)
    orchestrators = dict(values.get("ORCHESTRATORS") or {})
    checkpoints = dict(values.get("CHECKPOINTS") or {})
    operators = tuple(values.get("OPERATORS") or ())
    readonly_roles = tuple(values.get("READONLY_ROLES") or ())
    return orchestrators, checkpoints, operators, readonly_roles


@cache
def _load_algorithm_manifests() -> tuple[
    tuple[tuple[str, str], ...],
    tuple[tuple[str, str], ...],
    tuple[tuple, ...],
    tuple[tuple, ...],
]:
    algorithm_root = Path(__file__).resolve().parents[1] / "algorithm"
    orchestrators: list[tuple[str, str]] = []
    checkpoints: list[tuple[str, str]] = []
    operators: list[tuple] = []
    readonly_roles: list[tuple] = []
    if algorithm_root.is_dir():
        for manifest_path in sorted(algorithm_root.glob("*/manifest.py")):
            declared_orchestrators, declared_checkpoints, declared_operators, declared_roles = (
                _extract_manifest_constants(manifest_path)
            )
            orchestrators.extend(sorted(declared_orchestrators.items()))
            checkpoints.extend(sorted(declared_checkpoints.items()))
            operators.extend(declared_operators)
            readonly_roles.extend(declared_roles)
    return tuple(orchestrators), tuple(checkpoints), tuple(operators), tuple(readonly_roles)


def discover_algorithm_orchestrators() -> dict[str, str]:
    """Discover orchestrator entry modules from static algorithm manifests without importing."""
    orchestrators, _, _, _ = _load_algorithm_manifests()
    return dict(orchestrators)


def discover_algorithm_checkpoints() -> dict[str, str]:
    """Discover checkpoint modules from static algorithm manifests without importing."""
    _, checkpoints, _, _ = _load_algorithm_manifests()
    return dict(checkpoints)


@cache
def _load_algorithm_readonly_role_defaults() -> dict[str, dict[str, str]]:
    algorithm_root = Path(__file__).resolve().parents[1] / "algorithm"
    defaults: dict[str, dict[str, str]] = {}
    if algorithm_root.is_dir():
        for manifest_path in sorted(algorithm_root.glob("*/manifest.py")):
            declared_orchestrators, _, _, declared_roles = _extract_manifest_constants(manifest_path)
            if not declared_roles:
                continue
            role_map = {str(entry[0]): str(entry[1]) for entry in declared_roles if len(entry) >= 4}
            for alg_name in declared_orchestrators:
                defaults[str(alg_name)] = dict(role_map)
    return defaults


def algorithm_default_readonly_roles(algorithm_name: str) -> dict[str, str]:
    """Return default extended readonly role bindings declared by an algorithm manifest."""
    return dict(_load_algorithm_readonly_role_defaults().get(algorithm_name, ()))


def builtin_registry() -> OperatorRegistry:
    """Create an independent directory of orchestration and algorithm operator strategies."""
    registry = OperatorRegistry()
    for stage, name, implementation in _BUILTIN_ORCHESTRATION_PREFIXED:
        registry.register(
            stage,
            name,
            module=f"corsi.orchestration.operator.{stage}.{name}",
            implementation=implementation,
            bind_backend=(name == "resource_guard"),
        )
    for stage, name, module, implementation in _BUILTIN_ORCHESTRATION_EXPLICIT:
        registry.register(stage, name, module=module, implementation=implementation)
    _, _, algorithm_operators, readonly_roles = _load_algorithm_manifests()
    for entry in algorithm_operators:
        if len(entry) == 4:
            stage, name, module, implementation = entry
            bind_backend = False
        elif len(entry) == 5:
            stage, name, module, implementation, bind_backend = entry
        else:
            raise RegistryError(f"Invalid manifest operator declaration: {entry!r}")
        registry.register(stage, name, module=module, implementation=implementation, bind_backend=bind_backend)
    for entry in readonly_roles:
        if len(entry) == 4:
            role, name, module, implementation = entry
            writes_insights = False
        elif len(entry) == 5:
            role, name, module, implementation, writes_insights = entry
        else:
            raise RegistryError(f"Invalid manifest readonly role declaration: {entry!r}")
        registry.register_readonly_role(
            role,
            name,
            module=module,
            implementation=implementation,
            writes_insights=bool(writes_insights),
        )
    return registry


__all__ = [
    "OperatorEntry",
    "OperatorRegistry",
    "RegistryError",
    "builtin_registry",
    "discover_algorithm_checkpoints",
    "discover_algorithm_orchestrators",
]
