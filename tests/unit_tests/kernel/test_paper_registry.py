# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""The official and legacy Paper references resolve to the same built-in operators."""

import pytest
import yaml

from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.registry import builtin_registry
from tests.unit_tests.examples.paper_refinement.revision_cases import SCENARIO

pytestmark = pytest.mark.unit


def test_official_paper_recipe_resolves_generic_operators():
    recipe = yaml.safe_load((SCENARIO / "recipe.yaml").read_text())
    resolved = normalize_recipe(recipe, base_dir=SCENARIO, components=False)
    operators = resolved.config["orchestrator"]["operators"]
    assert builtin_registry().list(scope="specialized") == ()
    assert {stage: operators[stage]["name"] for stage in ("diagnose", "optimize", "filter", "gate")} == {
        "diagnose": "ArtifactDiagnoser",
        "optimize": "ArtifactPatch",
        "filter": "TaskFunctionFilter",
        "gate": "TaskFunctionGate",
    }
    assert all(operator["module"].startswith("corsi.orchestration.operator.") for operator in operators.values())
    assert resolved.config["evaluation"]["pairwise"]["name"] == "PaperPairwiseEvaluator"
