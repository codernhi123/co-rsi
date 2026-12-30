# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Method assembly and lifecycle helpers for built-in evolution algorithms."""

import shutil

from corsi.contracts.methods import (
    FLOW_STRATEGIES as FLOW_STRATEGIES,
)
from corsi.contracts.methods import (
    METHOD_FLOWS as METHOD_FLOWS,
)
from corsi.contracts.methods import (
    METHODS as METHODS,
)
from corsi.contracts.methods import (
    NORMAL_ENDINGS as NORMAL_ENDINGS,
)
from corsi.contracts.methods import (
    audit_eligible as audit_eligible,
)
from corsi.contracts.methods import (
    completed as completed,
)
from corsi.contracts.methods import (
    is_wallace_proposer as is_wallace_proposer,
)
from corsi.contracts.methods import (
    recipe_method as recipe_method,
)
from corsi.contracts.methods import (
    skips_initial_test_audit as skips_initial_test_audit,
)
from corsi.harness.worker_options import is_liteagent_editor as is_liteagent_editor
from corsi.substrate.configuration import fields


def method_recipe(method, path=None, *, sources=None):
    """Read the method overlay used by both direct Recipe and Experiment authors."""
    import hashlib
    from importlib.resources import files
    from pathlib import Path

    import yaml

    from corsi.application.experiment import _no_secrets
    from corsi.substrate.yaml_config import load_configuration

    resource = Path(path) if path is not None else files("corsi.algorithm").joinpath(method, "recipe.yaml")
    try:
        raw = resource.read_bytes()
        overlay = fields(load_configuration(raw), {"loop": {}, "scope_limit": None}, ("orchestrator",))
        overlay.pop("scope_limit", None)
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"Cannot load method Recipe {resource}: {type(exc).__name__}") from exc
    _no_secrets(overlay)
    if overlay["orchestrator"]["use"] != METHOD_FLOWS[method]:
        raise ValueError(f"Recipe orchestrator.use does not match {method}")
    if sources is not None:
        sources.append(dict(path=str(resource), sha256=hashlib.sha256(raw).hexdigest()))
    return overlay


def configure(config, *, sources=None, method=None):
    """Resolve an Experiment's selected method overlay before validating bindings."""
    import re

    from corsi.adapters.benchmark.pinned_data import full_pool
    from corsi.application.experiment import _merge
    from corsi.application.recipe.loader import infer_strategy
    from corsi.orchestration.assembly import load, operator_slots

    if method is None:
        method = infer_strategy(config.get("orchestrator"))
    if method not in METHODS:
        return None
    template = method_recipe(method, sources=sources)
    definition = template["orchestrator"]
    use = definition["use"]
    override = fields(config.get("orchestrator", {}), dict(use=use, config={}, operators={}))
    if override["use"] not in ("default", use):
        raise ValueError(f"orchestrator.use conflicts with method Recipe {use}")
    roles, fixed = operator_slots(use)
    allow_extended = load(use).allow_extended_readonly_roles
    if not isinstance(override["operators"], dict):
        raise ValueError("orchestrator.operators must be a mapping")
    for stage in override["operators"]:
        if stage in fixed:
            raise ValueError(f"orchestrator.operators.{stage}: fixed by this orchestrator")
        if stage not in roles:
            if allow_extended and isinstance(stage, str) and re.fullmatch(r"[a-z][a-z0-9_]*", stage):
                continue
            raise ValueError(f"orchestrator.operators.{stage}: not called by this orchestrator")
    flow_config = load(use).normalize_config(_merge(definition["config"], override["config"]))
    flow_config.pop("seed", None)
    scope_modules = (config.get("scope") or {}).get("modules")
    needs_modular_scope = method == "modular_rsi" and not flow_config.get("modules")
    has_scope_modules = isinstance(scope_modules, dict) and bool(scope_modules)
    if needs_modular_scope and has_scope_modules:
        flow_config = load(use).normalize_config(dict(flow_config, modules=scope_modules))
        flow_config.pop("seed", None)
    if method == "ace" and flow_config["mode"] != "offline":
        raise ValueError("Benchmark ACE requires offline mode")
    config["orchestrator"] = dict(use=use, config=flow_config, operators=override["operators"])
    optimize_override = override["operators"].get("optimize", {})
    if (
        method == "ahe"
        and isinstance(optimize_override, dict)
        and not optimize_override.keys() & {"use", "module", "name"}
    ):
        optimize = definition["operators"]["optimize"]
        optimize["use"] = "ahe_liteagent_mutator"
        del optimize["config"]["agent"], optimize["config"]["timeout"]
    if not isinstance(config.get("loop"), dict):
        raise ValueError("Native methods require a loop mapping")
    counts = config["evaluation"]["benchmark"]["config"]["counts"]
    loop = config["loop"]
    if full_pool(counts) and loop.get("max_attempts") is None:
        raise ValueError("Full-pool methods require explicit loop.max_attempts")
    if loop.get("max_attempts") is None:
        if method == "gepa":
            from corsi.algorithm.gepa.config import budget

            _, _, iterations = budget(flow_config, counts["train"], counts["val"], config["evaluation"]["repetitions"])
            loop["max_attempts"] = iterations or template["loop"].get("max_attempts", 100)
        elif method in ("ace", "skillopt", "evo_harness"):
            batches = (counts["train"] + flow_config["batch_size"] - 1) // flow_config["batch_size"]
            steps = flow_config["num_epochs"] * batches
            cap = template["loop"].get("max_attempts")
            loop["max_attempts"] = min(steps, cap) if cap else steps
        elif method == "autosaddler":
            loop["max_attempts"] = flow_config["max_iterations"]
        elif method == "harness2":
            loop["max_attempts"] = (
                counts["train"] if flow_config.get("per_domain_max_tasks") else flow_config["max_tasks"]
            )
        elif method == "textgrad":
            batches = (counts["train"] + flow_config["batch_size"] - 1) // flow_config["batch_size"]
            steps_limit = flow_config.get("steps_per_epoch")
            steps_per_epoch = min(batches, steps_limit) if steps_limit is not None else batches
            steps = flow_config["max_epochs"] * steps_per_epoch
            cap = template["loop"].get("max_attempts")
            loop["max_attempts"] = min(steps, cap) if cap else steps
        elif method == "miprov2":
            from corsi.algorithm.miprov2.config import resolve_search_dimensions

            dims = resolve_search_dimensions(flow_config)
            cap = template["loop"].get("max_attempts")
            loop["max_attempts"] = min(dims["num_trials"], cap) if cap else dims["num_trials"]
        elif method == "skilladam":
            step_span = (
                flow_config["batch_size"]
                if flow_config.get("validation_mode", "same_batch") == "same_batch"
                else flow_config["batch_size"] + flow_config["validation_batch_size"]
            )
            steps = (
                flow_config["max_iterations"]
                if flow_config.get("sampling_strategy") == "random"
                else min(counts["train"] // max(1, step_span), flow_config["max_iterations"])
            )
            extra = 1 if flow_config.get("stage0_enabled") else 0
            total = max(1, steps + extra)
            cap = template["loop"].get("max_attempts")
            loop["max_attempts"] = min(total, cap) if cap else total
        elif method == "dynamic_cheatsheet":
            steps = counts["train"] * flow_config["max_epochs"] * flow_config["max_num_rounds"]
            cap = template["loop"].get("max_attempts")
            loop["max_attempts"] = min(steps, cap) if cap else steps
        elif method == "memevolve":
            possible_rounds = counts["train"] // max(1, 2 * flow_config["batch_size"])
            active_rounds = max(1, min(flow_config["rounds"], possible_rounds))
            total = active_rounds * flow_config["candidates"]
            cap = template["loop"].get("max_attempts")
            loop["max_attempts"] = min(total, cap) if cap else total
        else:
            loop["max_attempts"] = template["loop"].get("max_attempts", 1)
    if loop.get("stage_timeout") is None:
        loop.pop("stage_timeout", None)
    config["loop"] = _merge(template["loop"], loop)
    return definition["operators"]


def harness_adaptations(policy, *, instruction_file, editable_paths=None):
    """Provide resource settings for the standard bindings in the method Recipe."""
    method = policy["strategy"]
    if method == "wallace":
        return dict(
            select=dict(
                module="corsi.algorithm.wallace.operators.select.wallace_wrs_selector",
                name="WallaceWRSSelector",
                config={},
            ),
            diagnose=dict(config={}),
            optimize=dict(config={}),
            filter=dict(
                module="corsi.algorithm.wallace.operators.filter.wallace_package_guard",
                name="WallacePackageGuard",
                config={},
            ),
        )
    if method in ("skillopt", "evo_harness", "skilladam"):
        return dict(diagnose=dict(config={}), optimize=dict(config={}))
    if method in (
        "dgm",
        "hyperagents",
        "meta_harness",
        "arbor",
        "adas",
        "darwinx",
        "modular_rsi",
        "autosaddler",
        "harness2",
        "memevolve",
    ):
        diagnose_cfg = dict(max_evidence_chars=policy["max_evidence_chars"])
        if method == "adas" and policy.get("edit_budget") is not None:
            diagnose_cfg["edit_budget"] = policy["edit_budget"]
        return dict(
            diagnose=dict(config=diagnose_cfg),
            optimize=dict(config=dict(objective=policy["objective"])),
        )
    if method == "ahe":
        return dict(
            diagnose=dict(config={}),
            optimize=dict(config=dict(optimization_object=dict(kind="harness"), objective=policy["objective"])),
            filter=dict(
                module="corsi.algorithm.ahe.operators.filter.ahe_manifest_filter",
                name="AHEManifestFilter",
                config=dict(required_entries={instruction_file: True} if instruction_file else {}),
            ),
        )
    if method == "opro":
        return dict(diagnose=dict(config={}), optimize=dict(config=dict(objective=policy["objective"])))
    paths = list(editable_paths) if editable_paths else ([instruction_file] if instruction_file else [])
    modules = dict(policy["modules"]) if policy.get("modules") else dict(instruction=paths)
    obj = dict(kind="instruction", paths=paths)
    if method in ("evoprompt", "dynamic_cheatsheet"):
        return dict(optimize=dict(config=dict(objective=policy["objective"], optimization_object=obj)))
    diagnose = dict(
        modules=modules,
        optimization_object=obj,
        history_enabled=False,
    )
    return dict(
        diagnose=dict(config=diagnose),
        optimize=dict(config=dict(objective=policy["objective"], optimization_object=obj)),
    )


def uses_method_flow(method, orchestrator):
    use = orchestrator.get("use")
    if method == "ahe" and use == "default":
        return is_liteagent_editor(orchestrator.get("operators", {}).get("optimize", {}))
    return use == METHOD_FLOWS.get(method)


def preflight(config):
    if not config["loop"]["max_attempts"]:
        return
    optimize = config.get("orchestrator", {}).get("operators", {}).get("optimize", {})
    if is_liteagent_editor(optimize):
        from corsi.harness.liteagent import check_resources

        if check_resources():
            raise ValueError("Built-in LiteAgent resources are unavailable")
        return
    if optimize.get("use") != "ahe_agentic_mutator" and optimize.get("name") != "AHEAgenticMutator":
        return
    options = optimize["config"]
    if options.get("sandbox", {}).get("profile") == "container":
        return
    from corsi.adapters.worker.agentic.cli import COMMANDS

    agent = options["agent"]
    command = agent.get("command") or COMMANDS.get(agent.get("backend", "workswarm"))
    if not command or shutil.which(command) is None:
        raise ValueError(
            "AHE external Agent executable unavailable; configure "
            "orchestrator.operators.optimize.config.agent before running"
        )
