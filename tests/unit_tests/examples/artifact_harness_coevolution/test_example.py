# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for the lightweight Artifact x Harness co-evolution reference example."""

from __future__ import annotations

import pytest
import yaml

from corsi.application.recipe.loader import load_config
from corsi.kernel.recipe import normalize_recipe
from examples.artifact_harness_coevolution.seed.src.pipeline import summarize_logs
from examples.artifact_harness_coevolution.src.evaluator import (
    PipelineBenchmark,
    iter_records,
    reference_summary,
)
from tests.support.paths import PROJECT

SCENARIO = PROJECT / "examples" / "artifact_harness_coevolution"

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("rel_path", ["coevolution.yaml", "variants/agentic.yaml"])
def test_example_recipes_load_and_freeze_cleanly(rel_path, local_component_checks):
    path = SCENARIO / rel_path
    raw_text = path.read_text(encoding="utf-8")
    assert "api_key:" not in raw_text

    loaded = load_config(path, components=False)
    assert loaded.warnings == []

    normalized = normalize_recipe(yaml.safe_load(raw_text), base_dir=path.parent)
    frozen = normalize_recipe(normalized.config, base_dir=path.parent, frozen=True)
    stages = frozen.config["orchestrator"]["config"]["stages"]
    assert [stage["id"] for stage in stages] == ["stage_artifact", "stage_harness"]
    assert stages[0]["phase"] == "artifact"
    assert stages[1]["phase"] == "harness"
    assert stages[1]["handoff_policy"] == "latest_promoted"
    assert stages[1]["operators"]["filter"]["name"] == "HarnessPolicyGuard"
    assert stages[1]["operators"]["gate"]["name"] == "NoiseTolerantGate"


def test_agentic_variant_configures_readonly_harness_guidance_and_runtime_filter(local_component_checks):
    path = SCENARIO / "variants" / "agentic.yaml"
    normalized = normalize_recipe(yaml.safe_load(path.read_text(encoding="utf-8")), base_dir=path.parent)
    artifact_opt = normalized.config["orchestrator"]["config"]["stages"][0]["operators"]["optimize"]
    assert artifact_opt["name"] == "ArtifactAgent"
    assert artifact_opt["config"]["harness_globs"] == ["agent_harness/*.md"]
    assert artifact_opt["config"]["max_harness_bytes"] == 8192
    assert artifact_opt["config"]["ignore_untracked_runtime_paths"] is True


def test_seed_pipeline_matches_reference_oracle():
    expected = reference_summary(101, 400)
    actual = summarize_logs(iter_records(101, 400))
    assert actual == expected
    assert actual["total_lines"] == 400
    assert len(actual["slowest_services"]) == 3


def test_benchmark_config_validation():
    resolved = PipelineBenchmark.resolve_config({}, base_dir=SCENARIO)
    assert resolved == {"ref_kb": 1500.0, "ref_ms": 25.0, "scale": 1}
    with pytest.raises(ValueError, match="outside allowed range"):
        PipelineBenchmark.resolve_config({"ref_kb": 0}, base_dir=SCENARIO)
