# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""All published research definitions round trip without external fragments."""

import json

import pytest
import yaml

from corsi.application.experiment import load_experiment, plan_experiment
from corsi.application.recipe.loader import run_mode
from corsi.harness.jiuwenswarm import source
from corsi.harness.jiuwenswarm.source import build
from corsi.kernel.recipe import load_recipe
from tests.support.paths import PROJECT

SINGLE_SKILL_EXAMPLES = ["alfworld/tsi.yaml", "polyglot/jiuwenswarm-skill.yaml", "spreadsheetbench/tsi.yaml"]
SINGLE_SKILL_EXAMPLES.extend(
    f"{name}/liteagent{suffix}.yaml" for name in ("mbpp", "gpqa") for suffix in ("", "-full")
)
ROOT = PROJECT / "examples/swebench"
SWARM_RSI = PROJECT / "examples/swarm_rsi"
PUBLIC_RESEARCH_RECIPES = (
    sorted(ROOT.glob("*.yaml"))
    + sorted(SWARM_RSI.glob("*.yaml"))
    + [PROJECT / "examples" / name for name in SINGLE_SKILL_EXAMPLES]
)


def test_swebench_recipes_have_no_nested_yaml_files():
    assert not list(ROOT.glob("*/*.yaml"))


@pytest.mark.parametrize(  # test-lint: allow-large-table (published research recipe completeness sweep)
    "path",
    PUBLIC_RESEARCH_RECIPES,
    ids=lambda path: path.relative_to(PROJECT).as_posix(),
)
def test_public_research_recipes_load_and_freeze_without_references(path, tmp_path, monkeypatch):
    monkeypatch.setattr(source, "load_environment", lambda _: {"files_sha256": "fixture"})
    monkeypatch.setattr(build, "baseline_files", lambda *_: {item: {} for item in source.declared_behavior_sources()})
    frozen_path = tmp_path / "frozen.yaml"
    content = None
    if path.name == "jiuwenswarm-hotpotqa-subtrees-ahe.yaml":
        config = yaml.safe_load(path.read_text())
        benchmark = config["evaluation"]["benchmark"]["config"]
        for split, count in benchmark["counts"].items():
            source_file = tmp_path / f"{split}.jsonl"
            records = [
                dict(
                    id=f"{split}-{index}",
                    question=f"What is {split} {index}?",
                    answer="example",
                    context=[["Title", ["Example supporting text."]]],
                )
                for index in range(count)
            ]
            source_file.write_text("".join(json.dumps(row) + "\n" for row in records))
            benchmark["splits"][split] = str(source_file)
        content = yaml.safe_dump(config).encode()
    resolved = load_experiment(path, content=content)
    assert [entry["path"] for entry in resolved["sources"]] == [str(path)], path
    frozen_path.write_text(yaml.safe_dump(resolved["config"]))
    assert load_experiment(frozen_path)["sha256"] == resolved["sha256"], path


def test_formal_swebench_recipes_share_test_conditions_and_source_seed():
    recipes = ROOT
    baseline, component, paired, source_baseline, control, source_paired = (
        yaml.safe_load((recipes / f"jiuwenswarm-{name}.yaml").read_text())
        for name in (
            "baseline",
            "component",
            "trace-comparison",
            "source-baseline",
            "ahe-control-formal",
            "dsh-ahe-formal",
        )
    )
    benchmark = baseline["evaluation"]["benchmark"]
    assert benchmark["config"]["counts"]["test"] == 24
    evaluation = baseline["evaluation"]
    assert evaluation["recovery"]["max_retries"] == 3
    assert evaluation["total_timeout"] > benchmark["config"]["counts"]["test"] * (
        evaluation["execution_timeout"] + evaluation["grading_timeout"]
    )
    for recipe in (component, paired, source_baseline, control, source_paired):
        assert recipe["evaluation"] == baseline["evaluation"]
    for recipe in (control, source_paired):
        assert source_baseline["target"] == recipe["target"]
        assert source_baseline["broker"] == recipe["broker"]
    assert run_mode(source_baseline) == "baseline"
    assert source_baseline["loop"]["max_attempts"] == 0
    assert source_baseline["orchestrator"]["use"] == "evaluation"


def test_dsh_baseline_evaluates_the_formal_held_out_test(tmp_path):
    recipes = ROOT
    path = recipes / "dsh-baseline.yaml"
    baseline = yaml.safe_load(path.read_text())
    assert run_mode(baseline) == "baseline"
    assert baseline["loop"]["max_attempts"] == 0
    assert baseline["orchestrator"]["use"] == "evaluation"
    baseline_bench = baseline["evaluation"]["benchmark"]
    assert baseline_bench["config"]["counts"] == {"train": 0, "val": 0, "test": 24}
    instances = baseline_bench["config"]["instances"]
    assert instances["train"] == instances["val"] == []

    dataset = plan_experiment(path, tmp_path / "input")["data_plan"]
    assert dataset["kind"] == "swebench_lite"
    assert dataset["cache_key"] == "b0dde1093fe417d83b7184254edf8199c1f0dff5"
    assert set(dataset["files"]) == {"test.parquet"}
    parquet = dataset["files"]["test.parquet"]
    assert parquet["sha256"] == "438e281d80587aa7be470896ce410557002fde02d2ceee3e099331d308f62dd3"


@pytest.mark.parametrize("name", ["jiuwenswarm-trace-comparison.yaml", "jiuwenswarm-dsh-ahe-formal.yaml"])
def test_dsh_baseline_matches_paired_recipe_contract(name):
    baseline = yaml.safe_load((ROOT / "dsh-baseline.yaml").read_text())
    baseline_bench = baseline["evaluation"]["benchmark"]
    paired = yaml.safe_load((ROOT / name).read_text())
    paired_bench = paired["evaluation"]["benchmark"]
    reference = paired["trace_reference"]
    assert baseline["target"] == {
        "kind": "agent",
        "backend": "dsh",
        "system_prompt": reference["system_prompt"],
        "runtime": reference["target"],
    }
    assert {k: v for k, v in baseline["evaluation"].items() if k != "benchmark"} == {
        k: v for k, v in paired["evaluation"].items() if k != "benchmark"
    }
    assert baseline["broker"]["max_calls"] == paired["broker"]["max_calls"]
    assert "artifact_stores" not in baseline["broker"]
    assert baseline_bench["config"]["instances"]["test"] == paired_bench["config"]["instances"]["test"]
    assert baseline_bench["use"] == paired_bench["use"]
    assert {key: baseline_bench["config"][key] for key in ("source", "seed")} == {
        key: paired_bench["config"][key] for key in ("source", "seed")
    }


@pytest.mark.parametrize("name", ["jiuwenswarm-component.yaml", "jiuwenswarm-trace-comparison.yaml"])
def test_formal_swebench_component_recipes_schedule_three_full_train_rounds(name):
    config = load_experiment(ROOT / name)["config"]
    assert config["loop"]["max_attempts"] == 3
    rollout_cfg = config["orchestrator"]["operators"]["rollout"]["config"]
    assert rollout_cfg == {"batch_size": 24, "num_epochs": 3}
    assert config["evaluation"]["benchmark"]["config"]["counts"]["train"] == rollout_cfg["batch_size"]


def test_terminal_bench_recipe_template_roundtrips(tmp_path):
    template = PROJECT / "examples/terminal_bench/skill-tsi.template.yaml"
    recipe = load_recipe(template, components=False)
    frozen = tmp_path / "frozen.yaml"
    frozen.write_text(yaml.safe_dump(recipe.config))
    assert load_recipe(frozen, components=False).config == recipe.config


@pytest.mark.parametrize("name", SINGLE_SKILL_EXAMPLES)
def test_single_skill_recipes_scope_edits_to_declared_skill(name):
    from corsi.application.evolution import compile_policy
    from corsi.application.harness import collect_seed_overlay, effective_resource_profile, resource_declaration
    from corsi.contracts.models import ScopeSpec
    from corsi.harness.registry import harness
    from corsi.substrate.storage.scope_guard import ScopeGuard

    path = PROJECT / "examples" / name
    resolved = load_experiment(path)["config"]
    target = resolved["target"]
    declared = target["components"]["skill"]
    assert len(declared) == 1
    selected = harness(target["backend"])
    resource_profile = effective_resource_profile(target, resolved.get("scope"))
    staged_files = (
        sorted(collect_seed_overlay(target["seed"], selected, profile=resource_profile)) if target.get("seed") else None
    )
    scope, _ = compile_policy(
        dict(resolved, target=target),
        selected.no_access,
        resource_declaration(selected, target.get("components"), profile=resource_profile, runtime=target.get("runtime")),
        instruction_file=selected.instruction_file,
        evolution_paths=selected.evolution_paths,
        backend=target["backend"],
        staged_files=staged_files,
    )
    assert scope["editable"] == declared
    guard = ScopeGuard(ScopeSpec(scope["editable"], scope["readonly"], scope["no_access"]))
    assert guard.resolve(declared[0]) == "editable"
    protected = ("prompts/system.md", "skills/other/SKILL.md", "tools/custom.py", "agent.yaml")
    statuses = {rel: guard.resolve(rel) for rel in protected}
    assert all(status != "editable" for status in statuses.values()), statuses
