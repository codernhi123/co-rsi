# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Operator discovery is deterministic metadata lookup, independent of imports."""

import builtins
from dataclasses import FrozenInstanceError

import pytest

from corsi.orchestration.registry import OperatorRegistry, RegistryError, builtin_registry

pytestmark = pytest.mark.unit


def test_builtin_discovery_without_imports(monkeypatch):
    def unexpected_import(*args, **kwargs):
        raise AssertionError("Discovery must not import implementations")

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "__import__", unexpected_import)
        registry = builtin_registry()
        entries = registry.list()
        selected = registry.resolve("select", "greedy_best")
    assert [(e.stage, e.name) for e in entries] == sorted(
        [
            ("diagnose", "jev_slice_diagnoser"),
            ("optimize", "model_recipe_optimizer"),
            ("filter", "jev_prob_guard"),
            ("filter", "jev_hook_live_guard"),
            ("diagnose", "ace_playbook_reflector"),
            ("diagnose", "ace_reflection"),
            ("diagnose", "adas_meta_agent"),
            ("diagnose", "ahe_debugger"),
            ("diagnose", "arbor_planner"),
            ("diagnose", "artifact_diagnoser"),
            ("diagnose", "artifact_agent_diagnoser"),
            ("diagnose", "artifact_joint_agent_diagnoser"),
            ("diagnose", "autosaddler_diagnoser"),
            ("diagnose", "darwinx_analyzer"),
            ("diagnose", "dgm_reflection"),
            ("diagnose", "evo_harness_reflection"),
            ("diagnose", "gepa_reflection"),
            ("diagnose", "harness2_proposer"),
            ("diagnose", "hybrid_coplay_diagnose"),
            ("diagnose", "hyperagents_meta_reflect"),
            ("diagnose", "memevolve_analyzer"),
            ("diagnose", "meta_harness_diagnose"),
            ("diagnose", "miprov2_proposer"),
            ("diagnose", "modular_rsi_diagnoser"),
            ("diagnose", "opro_history"),
            ("diagnose", "raw_passthrough"),
            ("diagnose", "skilladam_memory"),
            ("diagnose", "skillopt_reflection"),
            ("diagnose", "structured_rca_diagnoser"),
            ("diagnose", "textgrad_backward"),
            ("diagnose", "wallace_digester"),
            ("experience", "facts_only"),
            ("experience", "model_summary"),
            ("gate", "ahe_attribution_gate"),
            ("gate", "hybrid_coplay_gate"),
            ("gate", "noise_tolerant_gate"),
            ("gate", "population_admission_gate"),
            ("gate", "retention_cost_gate"),
            ("gate", "model_rsi_retention_cost_gate"),
            ("gate", "rrsi_gate"),
            ("gate", "simple_hillclimb_gate"),
            ("gate", "task_function_gate"),
            ("filter", "ace_playbook_guard"),
            ("filter", "ahe_manifest_filter"),
            ("filter", "harness_policy_guard"),
            ("filter", "resource_guard"),
            ("filter", "gepa_minibatch_guard"),
            ("filter", "novelty_and_minibatch_guard"),
            ("filter", "rrsi_critic"),
            ("filter", "task_function_filter"),
            ("filter", "wallace_package_guard"),
            ("optimize", "ace_playbook"),
            ("optimize", "ace_playbook_updater"),
            ("optimize", "adas_code_applier"),
            ("optimize", "agentic_mutator"),
            ("optimize", "ahe_agentic_mutator"),
            ("optimize", "ahe_liteagent_mutator"),
            ("optimize", "arbor_executor"),
            ("optimize", "artifact_patch"),
            ("optimize", "artifact_agent"),
            ("optimize", "artifact_single_patch"),
            ("optimize", "artifact_single_agent"),
            ("optimize", "autosaddler_editor"),
            ("optimize", "dc_curator"),
            ("gate", "group_lexicographic"),
            ("optimize", "direct_llm_patch"),
            ("optimize", "evo_harness_curator"),
            ("optimize", "evoprompt_evolver"),
            ("optimize", "gepa_instruction"),
            ("optimize", "harness2_editor"),
            ("optimize", "memevolve_generator"),
            ("optimize", "meta_harness_agentic_proposer"),
            ("optimize", "meta_prompt_repair"),
            ("optimize", "miprov2_composer"),
            ("optimize", "modular_rsi_editor"),
            ("optimize", "native_agent"),
            ("optimize", "opro_text"),
            ("optimize", "rrsi_patch"),
            ("optimize", "skilladam_proposal"),
            ("optimize", "skillopt_update"),
            ("optimize", "targeted_component_mutator"),
            ("optimize", "textgrad_updater"),
            ("optimize", "wallace_agent_proposer"),
            ("rollout", "ace_task_stream_sampler"),
            ("rollout", "cached_failure_sampler"),
            ("rollout", "full_or_random_sampler"),
            ("rollout", "gepa_minibatch_sampler"),
            ("select", "ace_current_selector"),
            ("select", "agent_tree_selector"),
            ("select", "ahe_current_selector"),
            ("select", "batch_function_selector"),
            ("select", "darwinx_complementary_selector"),
            ("select", "dgm_archive_selector"),
            ("select", "gepa_pareto_selector"),
            ("select", "greedy_best"),
            ("select", "hyperagents_parent_selector"),
            ("select", "latest_accepted"),
            ("select", "pareto_selector"),
            ("select", "wallace_wrs_selector"),
        ]
    )
    assert selected.module == "corsi.orchestration.operator.select.greedy_best"
    assert selected.implementation == "GreedyBest"
    assert selected in registry.list("select")
    assert len(registry.list("select")) == 12
    with pytest.raises(FrozenInstanceError):
        selected.name = "changed"


def test_custom_registration_conflicts_and_instance_ownership():
    first, second = builtin_registry(), builtin_registry()
    first.register("select", "custom", module="my_plugin", implementation="Outer.Select")
    first.register("gate", "custom", module="my_plugin", implementation="Gate")
    assert first.resolve("select", "custom").implementation == "Outer.Select"
    assert len(first.list()) == len(second.list()) + 2
    assert first.resolve("select", "custom").implementation == "Outer.Select"
    with pytest.raises(RegistryError, match="Unknown operator: select/custom"):
        second.resolve("select", "custom")
    with pytest.raises(RegistryError, match="Unknown operator: rollout/custom"):
        first.resolve("rollout", "custom")


@pytest.mark.parametrize("implementation", ["Outer.Select", "Other"])
def test_custom_registration_rejects_duplicate_name(implementation):
    first = builtin_registry()
    first.register("select", "custom", module="my_plugin", implementation="Outer.Select")
    with pytest.raises(RegistryError, match="already registered: select/custom"):
        first.register("select", "custom", module="my_plugin", implementation=implementation)


def test_invalid_registration_scope_is_rejected():
    with pytest.raises(RegistryError):
        OperatorRegistry().register("optimize", "bad", module="plugin", implementation="Agent", scope="other")


@pytest.mark.parametrize("stage", ["target", "Select", None])
def test_unknown_stages_are_rejected(stage):
    registry = OperatorRegistry()
    with pytest.raises(RegistryError, match="stage"):
        registry.register(stage, "custom", module="plugin", implementation="Select")
    with pytest.raises(RegistryError, match="stage"):
        registry.resolve(stage, "custom")
    if stage is not None:
        with pytest.raises(RegistryError, match="stage"):
            registry.list(stage)
    assert registry.list() == ()


@pytest.mark.parametrize("name", ["", "Custom", "has-dash", None])
def test_invalid_names_are_rejected(name):
    registry = OperatorRegistry()
    with pytest.raises(RegistryError, match="name"):
        registry.register("select", name, module="plugin", implementation="Select")
    with pytest.raises(RegistryError, match="name"):
        registry.resolve("select", name)
    assert registry.list() == ()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("module", ""),
        ("module", ".plugin"),
        ("module", "plugin."),
        ("module", "a..b"),
        ("module", "a-b"),
        ("module", None),
        ("module", []),
        ("implementation", ""),
        ("implementation", ".plugin"),
        ("implementation", "a-b"),
        ("implementation", None),
        ("implementation", []),
    ],
)
def test_invalid_implementation_reference_is_not_registered(field, value):
    registry = OperatorRegistry()
    reference = dict(module="plugin", implementation="Select")
    reference[field] = value
    with pytest.raises(RegistryError, match=field):
        registry.register("select", "custom", **reference)
    assert registry.list() == ()
