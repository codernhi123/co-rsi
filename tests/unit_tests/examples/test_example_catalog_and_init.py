# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify the unified fetch catalog, code-driven `corsi init`, and example recipes."""

from __future__ import annotations

import pytest

from corsi.application.catalog import get_example, list_examples, load_catalog
from corsi.application.experiment import load_experiment, plan_experiment
from corsi.application.init import init_project
from corsi.application.plan import build_plan
from tests.support.paths import PROJECT

pytestmark = pytest.mark.unit


def test_catalog_uses_unified_fetch_distribution_without_corsi_examples_package():
    catalog_dir = PROJECT / "corsi/application/catalog"
    assert (catalog_dir / "catalog.yaml").is_file()
    assert not (PROJECT / "corsi/examples").exists()
    assert not (PROJECT / "examples/searchqa_harness").exists()
    assert not (PROJECT / "examples/aime_harness").exists()

    assert list_examples(distribution="builtin") == []
    fetched = list_examples(distribution="fetch")
    names = {item["name"] for item in fetched}
    assert len(fetched) == 31
    assert {"hello_world", "searchqa", "aime", "workspace_quickstart", "workbuddy_office"} <= names

    ga_names = {item["name"] for item in fetched if item["maturity"] == "GA"}
    assert ga_names == {"hello_world", "searchqa", "aime", "workspace_quickstart"}

    catalog = load_catalog()
    assert set(catalog["configurations"]) == {
        "hello_world/recipe.yaml",
        "searchqa/recipe.yaml",
        "aime/recipe.yaml",
    }
    assert (PROJECT / "examples/searchqa/smoke_data.jsonl").is_file()
    assert get_example("searchqa")["distribution"] == "fetch"


def test_workbuddy_office_fetch_includes_both_examples_and_default_entry():
    entry = get_example("workbuddy_office")
    assert entry["distribution"] == "fetch"
    assert "archive" not in entry
    assert entry["path"] == "examples/workbuddy_office"
    assert entry["recipe"] == "examples/workbuddy_office/eval50.yaml"
    assert set(entry["required_files"]) == {"README.md", "eval50.yaml", "evolution.yaml"}
    for filename in entry["required_files"]:
        assert (PROJECT / entry["path"] / filename).is_file()


@pytest.mark.parametrize("name", ["hello_world", "searchqa", "aime"])
def test_each_ga_agent_example_loads_and_plans_offline_with_liteagent_default(name):
    canonical = PROJECT / f"examples/{name}/recipe.yaml"
    assert canonical.is_file()

    loaded = load_experiment(canonical)
    assert loaded["config"]["target"]["backend"] == "liteagent"

    plan = build_plan(canonical)
    assert plan["target"]["backend"] == "liteagent"
    assert plan["model_and_budget"]


def test_searchqa_evaluation_and_evolution_preserve_task_conditions(tmp_path):
    path = PROJECT / "examples/searchqa/recipe.yaml"
    baseline = plan_experiment(path, tmp_path / "baseline", operation="evaluate")
    evolution = plan_experiment(path, tmp_path / "evolution", operation="run")

    recipe = baseline["recipe"]
    assert recipe["orchestrator"]["use"] == "evaluation"
    assert recipe["worker"] is None
    assert recipe["loop"]["max_attempts"] == 0
    assert recipe["evaluation"] == evolution["recipe"]["evaluation"]
    assert recipe["target"] == evolution["recipe"]["target"]
    assert baseline["data_plan"] == evolution["data_plan"]
    assert baseline["profile"]["dataset_plan"]["options"]["counts"] == {"train": 6, "val": 3, "test": 3}


@pytest.mark.parametrize("preset", ["gepa", "ace", "ahe", "opro", "rrsi", "skillopt"])
def test_init_project_generates_offline_project_and_switches_ga_presets(tmp_path, preset):
    ws = tmp_path / f"proj-{preset}"
    meta = init_project(directory=ws, preset=preset)
    assert set(meta["files"]) == {".env.example", "README.md", "recipe.yaml"}
    assert meta["backend"] == "liteagent"
    assert meta["preset"] == preset

    loaded = load_experiment(ws / "recipe.yaml")["config"]
    assert loaded["evaluation"]["benchmark"]["use"] == "searchqa"
    plan = build_plan(ws / "recipe.yaml")
    assert plan["algorithm"]["preset"] == preset
    assert plan["algorithm"]["maturity"] == "GA"
    assert plan["evaluation"]["benchmark"] == "searchqa"


def test_optional_liteagent_dockerfile_is_standard_oci_outside_package():
    dockerfile = PROJECT / "containers" / "liteagent.Dockerfile"
    assert dockerfile.is_file()
    text = dockerfile.read_text(encoding="utf-8")
    import tomllib

    project = tomllib.loads((PROJECT / "pyproject.toml").read_text(encoding="utf-8"))
    copied = {src for line in text.splitlines() if line.startswith("COPY ") for src in line.split()[1:-1]}
    for source in project["tool"]["hatch"]["build"]["targets"]["wheel"]["force-include"]:
        assert source in copied, f"LiteAgent build is missing wheel input {source}"
    assert "syntax=" not in text
    assert "--mount=type=cache" not in text
    assert 'CMD ["liteagent-acp"]' in text
    assert not (PROJECT / "compose.yaml").exists()
