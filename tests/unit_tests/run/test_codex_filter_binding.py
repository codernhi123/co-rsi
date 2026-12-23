# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bind the Codex Target to its resource Filter and visible requirements."""

from corsi.application.experiment import plan_experiment
from tests.support.paths import PROJECT


def test_codex_filter_only_requires_visible_resources(tmp_path):
    plan = plan_experiment(
        PROJECT / "tests/fixtures/evolution/codex-searchqa.yaml",
        tmp_path / "input",
    )
    binding = plan["recipe"]["orchestrator"]["operators"]["filter"]
    required = binding["config"]["required_entries"]
    assert "python_core/__init__.py" not in required
    assert "python_core/loop.py" not in required  # Full validation belongs to candidate_check.
    assert required["AGENTS.md"] is True
    assert required["config.toml"] is True
    assert binding.get("name") == "ResourceGuard" or binding.get("use") == "resource_guard"
    assert binding["config"]["backend"] == "codex"


def test_direct_recipe_binds_generic_resource_filter_to_target(tmp_path):
    from corsi.application.harness import bind_target_scoped_filter
    from corsi.kernel.assembly import _behavior
    from corsi.kernel.recipe import normalize_recipe
    from corsi.kernel.runtime import implementation

    plan = plan_experiment(
        PROJECT / "tests/fixtures/evolution/codex-searchqa.yaml",
        tmp_path / "input",
    )
    recipe = plan["recipe"]
    recipe["orchestrator"]["operators"]["filter"] = dict(
        module="corsi.orchestration.operator.filter.resource_guard",
        name="ResourceGuard",
        config={"backend": "liteagent"},
    )
    normalized = normalize_recipe(recipe, base_dir=tmp_path, components=False).config
    assert normalized["orchestrator"]["operators"]["filter"]["config"]["backend"] == "codex"
    recipe["orchestrator"]["operators"]["filter"]["config"].pop("backend")
    archived = _behavior(recipe)
    assert archived["orchestrator"]["operators"]["filter"]["config"]["backend"] == "codex"
    assert recipe["orchestrator"]["operators"]["filter"]["config"] == {}

    # Kernel captures each implementation with a shallow copy before dispatch.
    # Binding an older run's Filter must leave its recorded config intact.
    dispatch = dict(module="corsi.orchestration.operator.filter.resource_guard", name="ResourceGuard", config={})
    frozen = implementation(dispatch, "check")
    bind_target_scoped_filter(recipe["target"], {"filter": dispatch})
    assert frozen["config"] == {}
    assert dispatch["config"]["backend"] == "codex"
