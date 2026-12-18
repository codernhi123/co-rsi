# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Method assembly and lifecycle helpers for built-in evolution algorithms."""

import shutil

from corsi.substrate.configuration import fields

NORMAL_ENDINGS = {
    "gepa": ("epoch_limit", "metric_budget", "attempt_limit"),
    "ace": ("stream_finished",),
    "ahe": ("max_steps", "target_score"),
    "skillopt": ("stream_finished",),
    "evo_harness": ("stream_finished",),
    "evoprompt": ("max_generations",),
    "dgm": ("max_generation",),
    "hyperagents": ("max_generation",),
    "meta_harness": ("max_iterations",),
    "hgm": ("hgm_evaluation_budget", "hgm_frontier_exhausted"),
    "arbor": ("max_cycles", "coordinator_stop", "convergence_stop", "frontier_exhausted"),
    "adas": ("max_generations",),
    "darwinx": ("total_steps", "pool_exhausted"),
    "modular_rsi": ("modular_evolution_completed",),
    "autosaddler": ("max_iterations", "max_rollouts"),
    "wallace": ("wallace_search_done",),
}


METHOD_FLOWS = {
    "gepa": "population",
    "ace": "ace",
    "ahe": "ahe",
    "opro": "opro",
    "skillopt": "skillopt",
    "evo_harness": "evo_harness",
    "evoprompt": "evoprompt",
    "dgm": "dgm",
    "hyperagents": "hyperagents",
    "meta_harness": "meta_harness",
    "arbor": "arbor",
    "adas": "adas",
    "darwinx": "darwinx",
    "modular_rsi": "modular_rsi",
    "autosaddler": "autosaddler",
    "wallace": "wallace",
}
FLOW_STRATEGIES = {flow: strategy for strategy, flow in METHOD_FLOWS.items()}
METHODS = frozenset(METHOD_FLOWS)


def method_recipe(method, path=None, *, sources=None):
    """Read the method overlay used by both direct Recipe and Experiment authors."""
    import hashlib
    from importlib.resources import files
    from pathlib import Path

    import yaml

    from corsi.run.experiment import _no_secrets
    from corsi.substrate.yaml_config import load_configuration

    resource = Path(path) if path is not None else files("library").joinpath("algorithms", method, "recipe.yaml")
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
    from corsi.adapters.benchmarks.pinned_data import full_pool
    from corsi.orchestration.assembly import load, operator_slots
    from corsi.run.config import infer_strategy
    from corsi.run.experiment import _merge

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
    if not isinstance(override["operators"], dict):
        raise ValueError("orchestrator.operators must be a mapping")
    for stage in override["operators"]:
        if stage in fixed or stage not in roles:
            reason = "fixed by this orchestrator" if stage in fixed else "not called by this orchestrator"
            raise ValueError(f"orchestrator.operators.{stage}: {reason}")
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
            from library.algorithms.gepa.config import budget

            _, _, iterations = budget(flow_config, counts["train"], counts["val"], config["evaluation"]["repetitions"])
            loop["max_attempts"] = iterations or template["loop"].get("max_attempts", 100)
        elif method in ("ace", "skillopt", "evo_harness"):
            batches = (counts["train"] + flow_config["batch_size"] - 1) // flow_config["batch_size"]
            steps = flow_config["num_epochs"] * batches
            cap = template["loop"].get("max_attempts")
            loop["max_attempts"] = min(steps, cap) if cap else steps
        elif method == "autosaddler":
            loop["max_attempts"] = flow_config["max_iterations"]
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
            diagnose=dict(config={}),
            optimize=dict(config={}),
            filter=dict(
                module="library.algorithms.wallace.operators.filter.wallace_package_guard",
                name="WallacePackageGuard",
                config={},
            ),
        )
    if method in ("skillopt", "evo_harness"):
        return dict(diagnose=dict(config={}), optimize=dict(config={}))
    if method in ("dgm", "hyperagents", "meta_harness", "arbor", "adas", "darwinx", "modular_rsi", "autosaddler"):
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
                module="library.algorithms.ahe.operators.filter.ahe_manifest_filter",
                name="AHEManifestFilter",
                config=dict(required_entries={instruction_file: True} if instruction_file else {}),
            ),
        )
    if method == "opro":
        return dict(diagnose=dict(config={}), optimize=dict(config=dict(objective=policy["objective"])))
    paths = list(editable_paths) if editable_paths else ([instruction_file] if instruction_file else [])
    modules = dict(policy["modules"]) if policy.get("modules") else dict(instruction=paths)
    obj = dict(kind="instruction", paths=paths)
    if method == "evoprompt":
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


def is_liteagent_editor(binding):
    return binding.get("use") == "ahe_liteagent_mutator" or (
        binding.get("module"),
        binding.get("name"),
    ) == ("library.algorithms.ahe.operators.optimize.ahe_liteagent_mutator", "AHELiteAgentMutator")


def is_wallace_proposer(binding):
    return binding.get("use") == "wallace_agent_proposer" or (
        binding.get("module"),
        binding.get("name"),
    ) == ("library.algorithms.wallace.operators.optimize.wallace_proposer", "WallaceAgentProposer")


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
        from corsi.agents.liteagent import check_resources

        if check_resources():
            raise ValueError("Built-in LiteAgent resources are unavailable")
        return
    if optimize.get("use") != "ahe_agentic_mutator" and optimize.get("name") != "AHEAgenticMutator":
        return
    options = optimize["config"]
    if options.get("sandbox", {}).get("profile") == "container":
        return
    from corsi.adapters.workers.agentic.cli import COMMANDS

    agent = options["agent"]
    command = agent.get("command") or COMMANDS.get(agent.get("backend", "workswarm"))
    if not command or shutil.which(command) is None:
        raise ValueError(
            "AHE external Agent executable unavailable; configure "
            "orchestrator.operators.optimize.config.agent before running"
        )


def recipe_method(flow):
    """Identify the built-in method behind a committed Recipe orchestrator."""
    return {**FLOW_STRATEGIES, "hgm": "hgm", "batch": "opro"}.get(flow)


def completed(report, config=None, *, recipe=None):
    if not report or report.get("complete_read") is False or not report.get("selected_version"):
        return False
    reason = report.get("reason")
    if reason in ("attempt_limit", "evaluation_only", "delivery_limit"):
        return True
    from corsi.run.config import infer_strategy

    method = (config or {}).get("method")
    if not method and isinstance(config, dict):
        method = infer_strategy(config.get("orchestrator"))
    if recipe:
        flow = recipe.get("orchestrator", {}).get("use")
        method = recipe_method(flow) or method
    return reason in NORMAL_ENDINGS.get(method, ())


def audit_eligible(report, config=None):
    if completed(report, config):
        return True
    return bool(
        report
        and report.get("complete_read") is not False
        and report.get("selected_version")
        and report.get("reason") == "deadline"
    )


def skips_initial_test_audit(report, config, *, root_id=None):
    """Apply the Experiment's automatic Test policy to the selected snapshot."""
    if not report or not config.get("loop", {}).get("max_attempts"):
        return False
    if config.get("audit_initial_version") is not False:
        return False
    initial = root_id if root_id is not None else report.get("root_id")
    return initial is not None and report.get("selected_version") == initial and audit_eligible(report, config)
