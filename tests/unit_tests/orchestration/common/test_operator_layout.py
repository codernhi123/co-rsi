# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Root-level modules are reserved for shared package infrastructure."""

import importlib
import inspect

import yaml

from tests.support.paths import PROJECT


def test_operator_helpers_are_organized_by_consumers():
    assert {path.name for path in (PROJECT / "corsi/orchestration/operator").glob("*.py")} == {
        "__init__.py",
        "_artifact_task.py",
        "_task_function.py",
    }


def test_algorithm_operators_are_registered_under_their_stage():
    from corsi.orchestration.registry import builtin_registry

    for entry in builtin_registry().list():
        if not entry.module.startswith("corsi.algorithm."):
            continue
        parts = entry.module.split(".")
        assert parts[3:5] == ["operators", entry.stage], entry
        algorithm = PROJECT / "corsi/algorithm" / parts[2]
        assert not (algorithm / "operators.py").exists(), entry
        assert PROJECT.joinpath(*parts).with_suffix(".py").is_file(), entry


def test_no_algorithm_has_top_level_operators_module():
    algorithms = PROJECT / "corsi/algorithm"
    for algorithm in sorted(algorithms.iterdir()):
        if algorithm.is_dir() and not algorithm.name.startswith("_"):
            assert not (algorithm / "operators.py").exists(), algorithm


def test_all_builtin_operators_resolve_to_stage_subclasses():
    from corsi.contracts import interfaces
    from corsi.orchestration.registry import builtin_registry

    stage_bases = {
        "select": interfaces.SelectOperator,
        "rollout": interfaces.RolloutOperator,
        "diagnose": interfaces.DiagnoseOperator,
        "optimize": interfaces.OptimizeOperator,
        "filter": interfaces.FilterOperator,
        "gate": interfaces.GateOperator,
        "experience": interfaces.ExperienceOperator,
    }
    for entry in builtin_registry().list():
        mod = importlib.import_module(entry.module)
        cls = mod
        for attr in entry.implementation.split("."):
            cls = getattr(cls, attr)
        assert isinstance(cls, type) and issubclass(cls, stage_bases[entry.stage]), entry


def test_all_builtin_orchestrators_are_importable():
    from corsi.orchestration.orchestrator import BUILTINS

    for name, modname in BUILTINS.items():
        mod = importlib.import_module(modname)
        assert hasattr(mod, "Orchestrator") or hasattr(mod, "run"), f"{name}: {modname}"


def test_all_validate_loop_hooks_match_contract():
    for path in sorted((PROJECT / "corsi").rglob("*.py")):
        if "def validate_loop(" not in path.read_text(encoding="utf-8"):
            continue
        modname = path.relative_to(PROJECT).with_suffix("").as_posix().replace("/", ".")
        mod = importlib.import_module(modname)
        params = list(inspect.signature(mod.validate_loop).parameters)
        assert params == ["config", "loop"], f"{modname}: {params}"


def test_all_registered_harness_manifests_are_valid_yaml():
    from corsi.harness.registry import HARNESSES

    for name, spec in HARNESSES.items():
        manifest = getattr(spec, "resource_manifest", None)
        if not manifest:
            continue
        path = PROJECT / "corsi/harness" / manifest
        assert path.is_file(), f"{name}: missing manifest {path}"
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(doc, dict), f"{name}: invalid YAML mapping in {path}"


def test_every_algorithm_has_one_recipe_and_its_own_orchestrator():
    from corsi.application.native_methods import method_recipe
    from corsi.orchestration.assembly import load

    algorithms = PROJECT / "corsi/algorithm"
    assert {path.name for path in algorithms.iterdir() if (path / "recipe.yaml").exists()} == {
        "gepa",
        "ace",
        "adas",
        "ahe",
        "arbor",
        "autosaddler",
        "darwinx",
        "rrsi",
        "opro",
        "skillopt",
        "skilladam",
        "memevolve",
        "dynamic_cheatsheet",
        "evo_harness",
        "evoprompt",
        "dgm",
        "hyperagents",
        "meta_harness",
        "modular_rsi",
        "hgm",
        "harness2",
        "wallace",
    }
    for method in (
        "gepa",
        "ace",
        "adas",
        "ahe",
        "arbor",
        "autosaddler",
        "darwinx",
        "rrsi",
        "opro",
        "skillopt",
        "skilladam",
        "memevolve",
        "dynamic_cheatsheet",
        "evo_harness",
        "evoprompt",
        "dgm",
        "hyperagents",
        "modular_rsi",
        "harness2",
        "wallace",
    ):
        use = "population" if method == "gepa" else method
        assert load(use).__name__ == f"corsi.algorithm.{method}.orchestrator"
        if method != "rrsi":
            assert method_recipe(method)["orchestrator"]["use"] == use
    assert load("hgm").__name__ == "corsi.algorithm.hgm.orchestrator"
    assert load("skilladam").__name__ == "corsi.algorithm.skilladam.orchestrator"


def test_algorithm_recipe_operator_configs_are_valid():
    from corsi.application.native_methods import METHOD_FLOWS, method_recipe
    from corsi.orchestration.assembly import load
    from corsi.orchestration.registry import builtin_registry

    registry = builtin_registry()
    algorithms = PROJECT / "corsi/algorithm"
    recipe_paths = sorted(algorithms.glob("*/recipe.yaml"))
    assert recipe_paths
    for recipe_path in recipe_paths:
        method = recipe_path.parent.name
        if method in METHOD_FLOWS:
            overlay = method_recipe(method)
        else:
            overlay = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
        orchestrator = overlay.get("orchestrator")
        assert isinstance(orchestrator, dict), method
        use = orchestrator.get("use")
        assert isinstance(use, str) and use, method
        flow = load(use)
        flow.normalize_config(orchestrator.get("config", {}))
        operators = orchestrator.get("operators")
        assert isinstance(operators, dict) and operators, method
        for stage, binding in operators.items():
            assert isinstance(binding, dict), (method, stage)
            op_name = binding.get("use")
            if op_name is not None:
                entry = registry.resolve(stage, op_name)
                module_name, impl_name = entry.module, entry.implementation
            else:
                module_name = binding.get("module")
                impl_name = binding.get("name")
            assert isinstance(module_name, str) and isinstance(impl_name, str), (method, stage)
            impl = getattr(importlib.import_module(module_name), impl_name)
            normalize = getattr(impl, "normalize_config", None)
            if callable(normalize):
                cfg = dict(binding.get("config", {}))
                if method in ("ace", "gepa") and stage == "diagnose":
                    cfg.setdefault("modules", {"instruction": ["prompts/system.md"]})
                    cfg.setdefault("optimization_object", {"kind": "instruction", "paths": ["prompts/system.md"]})
                if method in ("ace", "gepa") and stage == "optimize":
                    cfg.setdefault("optimization_object", {"kind": "instruction", "paths": ["prompts/system.md"]})
                normalize(cfg, base_dir=recipe_path.parent)
