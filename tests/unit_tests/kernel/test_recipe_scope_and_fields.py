# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Contracts for CATEGORIES, algorithm scope_limit, round max_attempts, seeds, artifact_group, and WARN channel."""

import importlib.util
from copy import deepcopy

import pytest
import yaml

from corsi.harness.components import CATEGORIES, rules
from corsi.kernel.recipe import RecipeError, normalize_recipe
from corsi.orchestration.assembly import load
from corsi.orchestration.orchestrator import BUILTINS
from corsi.orchestration.scope_limit import load_scope_limit, validate_scope_limit_declaration
from tests.support.paths import PROJECT
from tests.support.recipe import offline_recipe

pytestmark = pytest.mark.unit


def _load_lint_module():
    spec = importlib.util.spec_from_file_location("agent_lint_check", PROJECT / "scripts/agent_lint/check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _group_recipe(tmp_path):
    seed = tmp_path / "seed"
    seed.mkdir(parents=True, exist_ok=True)
    for role in ("alpha", "beta"):
        (seed / f"{role}.py").write_text("x = 1\n", encoding="utf-8")
    doc = yaml.safe_load((PROJECT / "examples/tetris_group/recipe-container.yaml").read_text(encoding="utf-8"))
    doc["target"]["source"] = str(seed)
    return doc


def _method_recipe(tmp_path, orchestrator_use, *, operators=None, scope=None, extra_config=None):
    seed = tmp_path / "seed"
    seed.mkdir(parents=True, exist_ok=True)
    (seed / "prompts").mkdir(exist_ok=True)
    (seed / "prompts/system.md").write_text("base system prompt\n", encoding="utf-8")
    (seed / "skills/main").mkdir(parents=True, exist_ok=True)
    (seed / "skills/main/SKILL.md").write_text("---\nname: main\ndescription: skill\n---\nbody\n", encoding="utf-8")
    (seed / "solver.py").write_text("def solve():\n    return 1\n", encoding="utf-8")
    doc = offline_recipe()
    doc["scope"] = scope or {"editable": ["prompts/system.md"], "readonly": [], "no_access": []}
    doc["orchestrator"] = {
        "use": orchestrator_use,
        "config": extra_config or {},
        "operators": operators
        or {
            "select": {"use": "greedy_best"},
            "rollout": {"use": "full_or_random_sampler"},
            "diagnose": {"use": "gepa_reflection"},
            "optimize": {"use": "gepa_instruction"},
            "filter": {"use": "gepa_minibatch_guard"},
            "gate": {"use": "population_admission_gate"},
        },
    }
    return doc


def test_categories_closed_vocabulary_and_lint_checks(tmp_path):
    assert CATEGORIES == frozenset({"prompt", "skill", "tool", "plugin", "code", "config"})
    with pytest.raises(ValueError, match="Unknown component category"):
        rules({"instruction": ["prompts/**"]})

    lint = _load_lint_module()
    assert lint.resource_manifest_diagnostics(PROJECT) == []
    assert lint.algorithm_recipe_diagnostics(PROJECT) == []

    bad_manifest = tmp_path / "corsi/harness/custom"
    bad_manifest.mkdir(parents=True)
    (bad_manifest / "resources.yaml").write_text("custom:\n  instruction:\n  - prompts/**\n", encoding="utf-8")
    assert any("RESOURCE_CATEGORY" in item for item in lint.resource_manifest_diagnostics(tmp_path))

    bad_algo = tmp_path / "corsi/algorithm/custom"
    bad_algo.mkdir(parents=True)
    (bad_algo / "recipe.yaml").write_text("name: custom\n", encoding="utf-8")
    assert any("ALGORITHM_SCOPE_LIMIT" in item for item in lint.algorithm_recipe_diagnostics(tmp_path))

    with pytest.raises(ValueError, match="Unknown field"):
        validate_scope_limit_declaration({"editable": ["prompt"], "readonly": [], "max_files": 1})


def test_algorithm_scope_limit_enforcement_full_recipe_rejection_and_frozen_bypass(tmp_path):
    assert load_scope_limit("population") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("ace") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("opro") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("skillopt") == {"editable": ["skill"], "readonly": []}
    assert load_scope_limit("skilladam") == {"editable": ["skill"], "readonly": "any"}
    assert load_scope_limit("evo_harness") == {"editable": ["skill"], "readonly": []}
    assert load_scope_limit("evoprompt") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("textgrad") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("miprov2") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("dynamic_cheatsheet") == {"editable": ["prompt"], "readonly": []}
    assert load_scope_limit("memevolve") == {"editable": ["code", "config"], "readonly": "any"}
    open_algos = (
        "ahe",
        "arbor",
        "dgm",
        "hyperagents",
        "meta_harness",
        "hgm",
        "rrsi",
        "adas",
        "modular_rsi",
        "darwinx",
        "autosaddler",
        "harness2",
    )
    for open_algo in open_algos:
        assert load_scope_limit(open_algo) == {"editable": "any", "readonly": "any"}
    assert load_scope_limit("default") is None

    # Full Recipe rejects top-level scope_limit declaration
    doc = _method_recipe(tmp_path, "default", operators={
        "select": {"use": "greedy_best"},
        "rollout": {"use": "full_or_random_sampler"},
        "diagnose": {"use": "raw_passthrough"},
        "optimize": {
            "use": "targeted_component_mutator",
            "config": {"objective": "improve"},
        },
        "filter": {"use": "resource_guard"},
        "gate": {"use": "simple_hillclimb_gate"},
    })
    doc["scope_limit"] = {"editable": ["prompt"], "readonly": []}
    with pytest.raises(RecipeError, match="scope_limit: .*cannot be set in a Recipe"):
        normalize_recipe(doc, base_dir=tmp_path, components=False)

    # Direct Recipe: SkillOpt rejects non-skill editable or readonly paths, bypasses when frozen=True
    skillopt_doc = _method_recipe(
        tmp_path,
        "skillopt",
        scope={"editable": ["prompts/system.md"], "readonly": [], "no_access": []},
        operators={
            "diagnose": {"use": "skillopt_reflection"},
            "optimize": {"use": "skillopt_update"},
            "filter": {"use": "resource_guard"},
        },
    )
    with pytest.raises(RecipeError, match="SkillOpt observes and edits only skills/"):
        normalize_recipe(skillopt_doc, base_dir=tmp_path, components=False)
    frozen_skillopt = normalize_recipe(skillopt_doc, base_dir=tmp_path, components=False, frozen=True)
    assert frozen_skillopt.config["scope"]["editable"] == ["prompts/system.md"]

    # Direct Recipe: population rejects readonly entries unless frozen=True
    pop_doc = _method_recipe(
        tmp_path,
        "population",
        scope={"editable": ["prompts/system.md"], "readonly": ["skills/main/SKILL.md"], "no_access": []},
    )
    with pytest.raises(RecipeError, match="scope.readonly: population does not permit readonly"):
        normalize_recipe(pop_doc, base_dir=tmp_path, components=False)
    assert normalize_recipe(pop_doc, base_dir=tmp_path, components=False, frozen=True)


def test_legacy_round_limit_rejected_and_rrsi_divisibility_removed(tmp_path):
    legacy_doc = _method_recipe(
        tmp_path,
        "population",
        extra_config={"max_iterations": 4},
    )
    with pytest.raises(RecipeError, match="orchestrator.config.max_iterations: Unknown field"):
        normalize_recipe(legacy_doc, base_dir=tmp_path, components=False)

    # RRSI interprets max_attempts as rounds (3 rounds with candidates_per_round=2 is valid)
    rrsi_doc = _method_recipe(
        tmp_path,
        "rrsi",
        operators={
            "select": {"use": "latest_accepted"},
            "rollout": {"use": "full_or_random_sampler"},
            "diagnose": {"use": "raw_passthrough"},
            "optimize": {"use": "rrsi_patch", "config": {"objective": "improve"}},
            "filter": {"use": "rrsi_critic"},
            "gate": {"use": "rrsi_gate"},
        },
        extra_config={"candidates_per_round": 2, "feedback_scope": "val_aggregates"},
    )
    rrsi_doc["loop"]["max_attempts"] = 3
    resolved_rrsi = normalize_recipe(rrsi_doc, base_dir=tmp_path, components=False)
    assert resolved_rrsi.config["loop"]["max_attempts"] == 3


def test_orchestrator_seed_retirement_and_frozen_exception(tmp_path):
    retired = frozenset(use for use in BUILTINS if load(use).retires_orchestrator_seed)
    assert retired == frozenset(
        {
            "population",
            "ace",
            "skillopt",
            "evo_harness",
            "evoprompt",
            "dgm",
            "hyperagents",
            "meta_harness",
            "arbor",
            "adas",
            "modular_rsi",
            "darwinx",
            "autosaddler",
            "harness2",
            "textgrad",
            "miprov2",
            "skilladam",
            "dynamic_cheatsheet",
            "memevolve",
            "artifact_group",
        }
    )
    doc = _method_recipe(tmp_path, "population", extra_config={"seed": 42})
    with pytest.raises(RecipeError, match="Use loop.run_seed instead of orchestrator.config.seed"):
        normalize_recipe(doc, base_dir=tmp_path, components=False)
    frozen = normalize_recipe(doc, base_dir=tmp_path, components=False, frozen=True)
    assert frozen.config["orchestrator"]["config"]["seed"] == 42


@pytest.mark.parametrize(
    "method",
    [
        "arbor",
        "evoprompt",
        "adas",
        "modular_rsi",
        "darwinx",
        "autosaddler",
        "harness2",
        "textgrad",
        "miprov2",
        "skilladam",
        "dynamic_cheatsheet",
        "memevolve",
    ],
)
def test_unified_experiment_plan_and_normalize_idempotent(tmp_path, method):
    from corsi.application.experiment import plan_experiment

    cfg_doc = {
        "name": f"searchqa-{method}",
        "target": {"kind": "agent", "backend": "liteagent", "runtime": {"trusted_model_gateway": True}},
        "orchestrator": {"preset": method},
        "evaluation": {"benchmark": {"use": "searchqa", "profile": "smoke"}},
    }
    if method in {"adas", "modular_rsi", "darwinx", "autosaddler", "harness2"}:
        cfg_doc["scope"] = {
            "editable": ["prompt", "code"],
            "readonly": [],
            "modules": {"instruction": ["prompts/system.md"], "core": ["runtime/agent.py"]},
        }
    elif method == "skilladam":
        cfg_doc["scope"] = {"editable": ["skill"], "readonly": ["prompt"]}
    elif method == "memevolve":
        cfg_doc["scope"] = {"editable": ["code", "config"], "readonly": ["prompt"]}
    cfg_path = tmp_path / f"{method}.yaml"
    cfg_path.write_text(yaml.safe_dump(cfg_doc, sort_keys=False), encoding="utf-8")
    plan_dir = tmp_path / f"plan-{method}"
    planned = plan_experiment(cfg_path, plan_dir)
    assert "seed" not in planned["recipe"]["orchestrator"]["config"]
    normalize_recipe(planned["recipe"], base_dir=plan_dir, components=False)


def test_artifact_group_three_stages_and_legacy_six_stages(tmp_path):
    doc = _group_recipe(tmp_path)
    resolved = normalize_recipe(doc, base_dir=tmp_path, components=False)
    assert set(resolved.config["orchestrator"]["operators"]) == {"optimize", "filter", "gate"}
    assert resolved.warnings == ()

    # evaluation_seed is preserved as domain seed
    with_eval_seed = deepcopy(doc)
    with_eval_seed["orchestrator"]["config"] = {"evaluation_seed": 7}
    assert normalize_recipe(with_eval_seed, base_dir=tmp_path, components=False).config["orchestrator"]["config"][
        "evaluation_seed"
    ] == 7

    # Legacy 6-stage group placeholders are rejected (both live and frozen)
    legacy = deepcopy(doc)
    legacy["orchestrator"]["operators"].update(
        {
            "select": {"use": "greedy_best"},
            "rollout": {"use": "full_or_random_sampler"},
            "diagnose": {"use": "raw_passthrough"},
        }
    )
    with pytest.raises(RecipeError, match="Stage is not called by this orchestrator"):
        normalize_recipe(legacy, base_dir=tmp_path, components=False)
    with pytest.raises(RecipeError, match="Stage is not called by this orchestrator"):
        normalize_recipe(legacy, base_dir=tmp_path, components=False, frozen=True)


def test_retired_experiments_directory_lint_rejects_files(tmp_path):
    check = _load_lint_module()

    assert check.retired_directory_diagnostics(tmp_path) == []
    rogue = tmp_path / "experiments/demo/pilot.yaml"
    rogue.parent.mkdir(parents=True)
    rogue.write_text("target:\n  kind: agent\n", encoding="utf-8")
    issues = check.retired_directory_diagnostics(tmp_path)
    assert len(issues) == 1
    assert "RETIRED_DIRECTORY" in issues[0]

    research = tmp_path / "docs/research/demo/README.md"
    research.parent.mkdir(parents=True)
    research.write_text("# retired\n", encoding="utf-8")
    issues = check.retired_directory_diagnostics(tmp_path)
    assert len(issues) == 2
    assert all("RETIRED_DIRECTORY" in item for item in issues)
    assert any(item.startswith("docs/research/") for item in issues)
