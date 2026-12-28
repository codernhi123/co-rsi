# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated CANNBench recipe assembly, knowledge bundle filtering, and seed freezing contracts."""

import pytest

from examples.cannbench.knowledge.build_bundle import SKILLS, build_bundle
from examples.cannbench.knowledge.knowledge_query import read, search
from examples.cannbench.optimize_operator import build_recipe, prepare_seed
from tests.unit_tests.adapters.benchmark.cannbench.product_inputs import inputs
from tests.unit_tests.examples.cannbench.knowledge_files import resources


@pytest.mark.parametrize("flow", ["default", "tree_exploration"])
def test_cann_profile_assembly_and_legacy_compatibility(tmp_path, monkeypatch, flow):
    from corsi.kernel import recipe as recipes

    original = recipes.normalize_recipe
    monkeypatch.setattr(recipes, "normalize_recipe", lambda config, **kw: original(config, components=False, **kw))
    dataset, source, _ = inputs(tmp_path)
    bundle = resources(tmp_path / "bundle")
    seed = prepare_seed(
        source,
        tmp_path / "seed",
        dataset_root=dataset,
        operator="level1/exp",
        knowledge_dir=bundle,
        optimization_flow=flow,
    )
    config = build_recipe(
        dataset,
        seed,
        operator="level1/exp",
        evaluation={
            "command": "bash scripts/run_evaluation.sh --device-id {device}",
            "timeout": 30,
        },
        optimization_flow=flow,
    ).config
    stages = config["orchestrator"]["operators"]
    from corsi.orchestration.registry import builtin_registry

    generic_modules = {entry.module for entry in builtin_registry().list(scope="generic")}
    assert all(binding["module"] in generic_modules for binding in stages.values())
    assert config["orchestrator"]["use"] == flow
    if flow == "tree_exploration":
        assert stages["select"]["name"] == "BatchFunctionSelector"
        assert stages["select"]["config"]["count"] == 4
        assert stages["diagnose"]["name"] == "JointArtifactAgentDiagnoser"
        assert stages["diagnose"]["config"]["benchmark_tools"] == []
        assert stages["optimize"]["config"]["benchmark_tools"] == []
        assert stages["filter"]["config"]["parameters"] == {}
        assert stages["diagnose"]["config"]["delivery_policy"] == "strict"
        assert stages["gate"]["config"]["function"]["name"] == "admit_exploration"
        assert config["loop"]["scheduling"]["quotas"]["compute"]["slots"] == 4
        assert config["loop"]["scheduling"]["quotas"]["search"]["frontier"] == 4
        assert config["evaluation"]["benchmark"]["config"]["eval"]["device_selection"]["policy"] == "least_busy"
        assert "platform" in (seed / "context/IMPLEMENT.md").read_text()
    else:
        assert stages["select"]["name"] == "GreedyBest"
        assert stages["optimize"]["config"]["benchmark_tools"] == []
        assert stages["filter"]["config"]["parameters"] == {}
        assert stages["gate"]["config"]["function"]["name"] == "admit"
    assert stages["optimize"]["config"]["delivery_policy"] == "platform"
    assert not stages["optimize"]["config"]["session_service"]["config"]["require_delivery_validation"]


def test_cann_parallel_agent_selector_remains_explicitly_available(tmp_path, monkeypatch):
    from corsi.kernel import recipe as recipes

    original = recipes.normalize_recipe
    monkeypatch.setattr(recipes, "normalize_recipe", lambda config, **kw: original(config, components=False, **kw))
    dataset, source, _ = inputs(tmp_path)
    seed = prepare_seed(
        source,
        tmp_path / "seed",
        dataset_root=dataset,
        operator="level1/exp",
        knowledge_dir=resources(tmp_path / "kb"),
        optimization_flow="tree_exploration",
    )
    config = build_recipe(
        dataset,
        seed,
        operator="level1/exp",
        evaluation={"command": "unused", "timeout": 30},
        optimization_flow="tree_exploration",
        exploration_workers=6,
        operator_overrides={"select": "agent_tree_selector"},
    ).config
    binding = config["orchestrator"]["operators"]["select"]
    assert binding["name"] == "AgentTreeSelector"
    assert binding["config"]["count"] == 6
    assert binding["config"]["agent"]["backend"] == "workswarm"


def test_bundle_filters_platform_status_backend_and_adapts_skills(tmp_path):
    local, upstream, knowledge, legacy = [tmp_path / p for p in ("local", "upstream", "knowledge", "legacy")]
    for name in SKILLS:
        path = local / name
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text(
            "# skill\n**当前环境**：A3 服务器，CANN 8.5.0\nUB 复用与扩满\n", encoding="utf-8"
        )
        (path / "a3").mkdir()
        (path / "a3/legacy.md").write_text("old")
        (path / "scripts").mkdir()
        (path / "scripts/benchmark.py").write_text("never expose executable experiments")
    legacy.mkdir()
    for name in ("arch-950", "memory-copy", "pipeline", "precision", "ub"):
        (legacy / f"{name}.md").write_text("# hardware")
    for name, branch, platform, status in (
        ("valid", "ops/ascendc", "950", "stable"),
        ("common", "common", "agnostic", "stable"),
        ("old", "ops/ascendc", "A3", "stable"),
        ("draft", "ops/ascendc", "950", "draft"),
        ("other", "ops/triton", "950", "stable"),
    ):
        path = knowledge / "knowledge" / branch / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\ntitle: {name}\nstatus: {status}\nplatforms: [{platform}]\n---\nDataCopyPad signature",
            encoding="utf-8",
        )
    output = tmp_path / "bundle"
    manifest = build_bundle(output, local_skills=local, upstream_skills=upstream, knowledge=knowledge, legacy_kb=legacy)
    assert manifest["cards"] == 2
    assert not (output / "knowledge/ops/triton").exists()
    assert not list(output.rglob("legacy.md")) and not list(output.rglob("benchmark.py"))
    assert not (output / "kb/frameworks.md").exists()
    assert "用满 UB 为目标" in (output / "skills/ascendc-tiling-design/SKILL.md").read_text(encoding="utf-8")
    results = search(output, "DataCopyPad")
    assert results["matches"] == 2
    assert all(r["status"] == "stable" for r in results["results"])
    card = results["results"][0]["path"]
    assert read(output, card).encode("utf-8") == (knowledge / card).read_bytes()
    with pytest.raises(ValueError, match="bundle-relative"):
        read(output, "../private.md")
    assert "完整工程重构" in (output / "skills/ascendc-perf-optimize/SKILL.md").read_text(encoding="utf-8")
    with pytest.raises(FileExistsError):
        build_bundle(
            output,
            local_skills=local,
            upstream_skills=upstream,
            knowledge=knowledge,
            legacy_kb=legacy,
        )


def test_task_files_are_frozen_and_source_bundle_is_preserved(tmp_path):
    dataset, source, _ = inputs(tmp_path)
    bundle = resources(tmp_path / "bundle")
    seed = prepare_seed(source, tmp_path / "seed", dataset_root=dataset, operator="level1/exp", knowledge_dir=bundle)
    missing = [name for name in ("KNOWLEDGE.md", "task.json", "DIAGNOSIS.md", "IMPLEMENT.md") if not (seed / "context" / name).is_file()]
    assert not missing, f"missing context files: {missing}"
    assert (seed / "context/knowledge/ROUTING.md").read_bytes() == (bundle / "ROUTING.md").read_bytes()
    assert not (seed / "context/golden.py").exists()
    (bundle / "ROUTING.md").write_text("external change")
    assert (seed / "context/knowledge/ROUTING.md").read_text() != "external change"


def test_formal_recipe_rejects_missing_knowledge_before_agent_launch(tmp_path):
    dataset, source, _ = inputs(tmp_path)
    seed = prepare_seed(source, tmp_path / "seed", dataset_root=dataset, operator="level1/exp")
    with pytest.raises(ValueError, match="prepared knowledge snapshot"):
        build_recipe(dataset, seed, operator="level1/exp", evaluation=dict(command="unused", timeout=10))
