# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recipe validation of evaluation-only and method-owned stages."""

import pytest
import yaml

from corsi.kernel.recipe import RecipeError, normalize_recipe
from corsi.kernel.runtime import operator_class
from tests.support.paths import PROJECT


def test_evaluation_entry_loads_and_enforces_zero_attempts(recipe_config, tmp_path):
    from corsi.orchestration.assembly import assemble, load
    from corsi.orchestration.orchestrator import default

    entry = load("evaluation")
    assert entry.normalize_config({}) == {}
    assert entry.prepare({}) == ({}, {}, False)
    assert type(assemble("evaluation", {}).algorithm) is default.Orchestrator
    recipe_config["orchestrator"] = dict(use="evaluation", config={}, operators={})
    recipe_config["worker"] = None
    recipe_config["loop"]["max_attempts"] = 0
    assert normalize_recipe(recipe_config, base_dir=tmp_path, components=False)
    recipe_config["loop"]["max_attempts"] = 1
    with pytest.raises(RecipeError, match=r"loop\.max_attempts=0"):
        normalize_recipe(recipe_config, base_dir=tmp_path, components=False)


@pytest.mark.parametrize(
    "method, stages, conflict",
    [
        ("ace", {"rollout", "diagnose", "optimize", "filter"}, "select"),
        ("ahe", {"rollout", "diagnose", "optimize", "filter", "gate"}, "gate"),
    ],
)
def test_method_recipe_rejects_explicit_unavailable_stages(recipe_config, tmp_path, method, stages, conflict):
    overlay = yaml.safe_load((PROJECT / f"corsi/algorithm/{method}/recipe.yaml").read_text())
    recipe_config["orchestrator"] = overlay["orchestrator"]
    result = normalize_recipe(recipe_config, base_dir=tmp_path, components=False)
    actual = result.config["orchestrator"]["operators"]
    assert actual.keys() == stages
    if method == "ahe":
        assert actual["gate"]["name"] == "AHEAttributionGate"
    overlay["orchestrator"]["operators"][conflict] = {
        "use": "greedy_best" if method == "ace" else "ahe_attribution_gate"
    }
    with pytest.raises(RecipeError, match=rf"orchestrator.operators.{conflict}"):
        normalize_recipe(recipe_config, base_dir=tmp_path, components=False)


@pytest.mark.parametrize(
    "method, bindings",
    [
        (
            "gepa",
            dict(
                rollout="GEPAMinibatchSampler",
                diagnose="GEPAReflectionDiagnoser",
                optimize="GEPAInstructionMutator",
                filter="GEPAMinibatchGuard",
            ),
        ),
        (
            "ace",
            dict(
                rollout="ACETaskStreamSampler",
                diagnose="ACEPlaybookReflector",
                optimize="ACEPlaybookUpdater",
                filter="ACEPlaybookGuard",
            ),
        ),
        ("opro", dict(diagnose="OPROHistoryDiagnoser", optimize="OPROTextOptimizer", filter="ResourceGuard")),
        (
            "ahe",
            dict(
                rollout="FullOrRandomSampler",
                diagnose="AHEDebugger",
                optimize="AHEAgenticMutator",
                gate="AHEAttributionGate",
            ),
        ),
    ],
)
def test_algorithm_recipe_resolves_its_own_stages(recipe_config, tmp_path, method, bindings):
    overlay = yaml.safe_load((PROJECT / f"corsi/algorithm/{method}/recipe.yaml").read_bytes())
    recipe_config["orchestrator"] = overlay["orchestrator"]
    recipe_config["loop"].update(overlay["loop"])
    recipe = normalize_recipe(recipe_config, base_dir=tmp_path, components=False).config
    operators = recipe["orchestrator"]["operators"]
    assert {stage: operators[stage]["name"] for stage in bindings} == bindings
    def _check_stage(stage: str) -> None:
        binding = operators[stage]
        assert "method" not in binding["config"]
        operator_class(binding).normalize_config(binding["config"], base_dir=tmp_path)

    _check_stage("diagnose")
    _check_stage("optimize")
    if method == "opro":
        assert operators.keys() == bindings.keys()
        assert recipe["loop"]["max_attempts"] > 0
