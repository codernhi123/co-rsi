# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare and freeze the DSH reference for a trace-comparison Experiment."""

import asyncio
import os
import re
import sys
from copy import deepcopy
from pathlib import Path

import yaml

from corsi.adapters.benchmark.swebench.data import LITE_SOURCE
from corsi.adapters.benchmark.swebench.reports.reference import read_historical_parent, read_reference
from corsi.report.publication import metadata, publish
from corsi.substrate.configuration import integer
from corsi.substrate.process.environment import child_environment
from corsi.substrate.process.supervision import ProcessRun
from corsi.substrate.storage._archive_storage import checked_path

DIAGNOSE = ("corsi.algorithm.ahe.swebench.operators.diagnose.trace_comparison", "TraceComparisonDiagnose")
AHE_DIAGNOSE = ("corsi.algorithm.ahe.swebench.operators.diagnose.swebench_ahe", "SwebenchAHEDebugger")
SOURCE_EDITOR = (
    "corsi.algorithm.ahe.swebench.operators.optimize.jiuwenswarm_ahe",
    "AHEJiuwenSwarmMutator",
)
BROKER_REFERENCES = ("broker_url_env", "broker_secret_file_env")


def _environment_name(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Z_][A-Z0-9_]*", value) is not None


def _archive_from_environment(key):
    value = os.environ.get(key)
    if not value or not Path(value).is_absolute():
        raise ValueError(f"Historical Train reference requires an absolute directory in {key}")
    return Path(value).resolve(strict=True)


def validate(config):
    """Check the reference declaration without preparing data or calling either model."""
    declaration = config.get("trace_reference")
    flow = config["orchestrator"]
    diagnose = flow["operators"].get("diagnose", {})
    binding = (diagnose.get("module"), diagnose.get("name"))
    selected = binding in (DIAGNOSE, AHE_DIAGNOSE)
    if declaration is None and not selected:
        return
    target = config["target"]
    source = target["backend"] == "jiuwenswarm-source"
    optimize = flow["operators"].get("optimize", {})
    source_editor = (optimize.get("module"), optimize.get("name")) == SOURCE_EDITOR
    editor_config = optimize.get("config", {})
    component = binding == DIAGNOSE and flow.get("use") == "default"
    if source and binding != AHE_DIAGNOSE and not (component and source_editor):
        raise ValueError(
            "Paired JiuwenSwarm source evolution requires SwebenchAHEDebugger with the AHE flow, "
            "or TraceComparisonDiagnose and AHEJiuwenSwarmMutator with the default flow"
        )
    if binding == AHE_DIAGNOSE and (not source or flow.get("use") != "ahe"):
        raise ValueError("Paired AHE diagnosis requires the JiuwenSwarm source Target and AHE flow")
    if source and component and editor_config.get("require_trace_evidence"):
        raise ValueError("TraceComparisonDiagnose requires Optimize require_trace_evidence to be disabled")
    benchmark = config["evaluation"]["benchmark"]
    selection = benchmark.get("config", {})
    invalid_reference = "Trace comparison requires a SWE-bench Lite JiuwenSwarm evolution and managed reference"
    if not selected:
        raise ValueError(invalid_reference)
    if (
        benchmark.get("use") != "swebench"
        or selection.get("source") != LITE_SOURCE
        or not (selection.get("instances") or {}).get("train")
    ):
        raise ValueError(invalid_reference)
    if (
        target["backend"] not in ("jiuwenswarm", "jiuwenswarm-source")
        or config["loop"]["max_attempts"] < 1
        or diagnose.get("config", {}).get("reference") is not None
    ):
        raise ValueError(invalid_reference)
    if not isinstance(declaration, dict):
        raise ValueError("Expected a DSH Target and system prompt")
    fields = set(declaration) - {"source", "max_frozen_events"}
    if "max_frozen_events" in declaration:
        integer(declaration["max_frozen_events"], "trace_reference.max_frozen_events", 1)
    reference_workspace_root = editor_config.get("reference_workspace_root")
    if source_editor:
        worker = config.get("worker", {})
        operations = worker.get("operations", ["ask", "edit"])
        if worker.get("backend") != "jiuwenswarm" or not isinstance(operations, list) or "ask" not in operations:
            raise ValueError("AHEJiuwenSwarmMutator requires a JiuwenSwarm Worker with ask enabled")
    if "reference_source" in editor_config:
        raise ValueError("Experiment preparation binds the DSH reference source")
    if "source" in declaration:
        if not source_editor:
            raise ValueError("DSH reference source requires AHEJiuwenSwarmMutator")
        if not isinstance(reference_workspace_root, str) or not reference_workspace_root.strip():
            raise ValueError("DSH reference source requires Optimize reference_workspace_root")
        source_options = declaration["source"]
        if not isinstance(source_options, dict) or set(source_options) - {"checkout_env"}:
            raise ValueError("DSH reference source accepts only an optional checkout_env")
        if "checkout_env" in source_options and not _environment_name(source_options["checkout_env"]):
            raise ValueError("Invalid DSH source checkout environment variable name")
    if source_editor:
        hints = diagnose.get("config", {}).get("source_hints")
        dsh_hint = hints.get("dsh_bash") if isinstance(hints, dict) else None
        if isinstance(dsh_hint, dict) and dsh_hint.get("workspace_root") != reference_workspace_root:
            raise ValueError(
                "Diagnose source_hints.dsh_bash.workspace_root must match Optimize reference_workspace_root"
            )
    if "archive_env" in declaration:
        if fields != {"archive_env"} or not _environment_name(declaration["archive_env"]):
            raise ValueError("Expected a historical archive environment reference for JiuwenSwarm source")
        return
    required = {"target", "system_prompt"}
    if fields not in (required, required | set(BROKER_REFERENCES)):
        raise ValueError("Expected a DSH Target and system prompt, with optional Broker environment references")
    for key in BROKER_REFERENCES:
        if key in declaration and not _environment_name(declaration[key]):
            raise ValueError("Invalid DSH environment variable name: " + key)
    if not isinstance(declaration["system_prompt"], str) or not declaration["system_prompt"].strip():
        raise ValueError("DSH reference requires a system prompt")
    from corsi.harness.harness_options import normalize_native

    normalize_native(dict(declaration["target"], backend="dsh"), Path.cwd())


def child_config(config):
    """Use the parent Train tasks as the DSH evaluation's sealed Test set."""
    declaration = config["trace_reference"]
    evaluation = deepcopy(config["evaluation"])
    benchmark = evaluation["benchmark"]
    selection = benchmark["config"]
    tasks = list(selection["instances"]["train"])
    selection["instances"] = dict(train=[], val=[], test=tasks)
    selection["counts"] = dict(train=0, val=0, test=len(tasks))
    loop = deepcopy(config["loop"])
    loop["max_attempts"] = 0
    loop.pop("candidate_train", None)
    loop.pop("stage_overrides", None)
    child = dict(
        name="swebench-dsh-train-reference",
        target=dict(
            kind="agent",
            backend="dsh",
            system_prompt=declaration["system_prompt"],
            runtime=deepcopy(declaration["target"]),
        ),
        loop=loop,
        evaluation=evaluation,
        orchestrator=dict(use="evaluation", operators={}),
    )
    broker = deepcopy(config.get("broker") or {})
    stores = {
        name: deepcopy(value)
        for name, value in broker.get("artifact_stores", {}).items()
        if isinstance(value, dict) and "dataset_cache" in value
    }
    if stores:
        broker["artifact_stores"] = stores
    else:
        broker.pop("artifact_stores", None)
    if broker:
        child["broker"] = broker
    return child


def broker_readiness(config):
    """Check the live reference Broker before allocating an Experiment directory."""
    declaration = config.get("trace_reference")
    if not declaration or "archive_env" in declaration:
        return []

    from corsi.harness.harness_options import normalize_native
    from corsi.harness.registry import harness
    from corsi.kernel.dispatch.broker_env import (
        check_external_budgets,
        external_client,
        gateway_policy,
        model_call_cap,
    )
    from corsi.substrate.diagnostics import check

    names = tuple(declaration[key] for key in BROKER_REFERENCES if key in declaration)
    try:
        options = normalize_native(dict(declaration["target"], backend="dsh"), Path.cwd())
        selected = [(options, harness("dsh"))]
        if not names:
            with model_call_cap(config.get("broker", {}).get("max_calls")):
                gateway_policy(selected)
            return [check("broker.dsh_reference", "pass", "Local DSH gateway configuration is valid")]
        client = external_client(names)
        if client is None:
            raise ValueError("Configure both " + " and ".join(names))
        check_external_budgets(client, selected)
    except (OSError, ValueError, RuntimeError) as exc:
        return [check("broker.dsh_reference", "fail", "DSH reference Broker is not ready", remediation=str(exc))]
    return [
        check(
            "broker.dsh_reference",
            "pass",
            "DSH reference Broker authenticated; Messages capability and call budget valid",
        )
    ]


async def _evaluate(command, *, environment, cwd, timeout, cancelled):
    process = ProcessRun()
    working = asyncio.create_task(
        process.execute(
            command,
            b"",
            cwd=cwd,
            env=environment,
            timeout=timeout,
            output_limit=256 * 1024,
        )
    )
    try:
        while not working.done():
            if cancelled():
                raise InterruptedError("DSH reference cancelled")
            await asyncio.wait((working,), timeout=0.25)
        await working
    finally:
        if not working.done():
            working.cancel()
            try:
                await working
            except asyncio.CancelledError:
                pass
    if process.state["returncode"] != 0 or process.cleanup_error:
        details = process.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise ValueError("DSH reference did not complete: " + (details[-1] if details else process.reason))


def prepare_reference(root, config, *, dataset_cache, offline, cancelled, load_experiment=None):
    """Run or resume the same child evaluation and bind a verified reference."""
    from corsi.kernel.dispatch.broker_env import BROKER_ENV
    if load_experiment is None:
        raise ValueError("load_experiment callback is required")

    declaration = config["trace_reference"]
    reference_options = {"max_frozen_events": declaration.get("max_frozen_events")}
    if "source" in declaration:
        from corsi.harness.dsh import release_identity

        reference_options["expected_release"] = release_identity()
    if "archive_env" in declaration:
        if cancelled():
            raise InterruptedError("Historical Train reference preparation cancelled")
        archive = _archive_from_environment(declaration["archive_env"])
        tasks = config["evaluation"]["benchmark"]["config"]["instances"]["train"]
        reference = read_reference(archive / "dsh-reference", tasks, allow_subset=True, **reference_options)
        if config["orchestrator"].get("use") == "default":
            return reference
        return dict(reference, historical_parent=read_historical_parent(archive, tasks))

    child = root / "dsh-reference"
    projection = child_config(config)
    config_path = root / "reports/dsh-reference.yaml"
    projection_yaml = yaml.safe_dump(projection, sort_keys=False).encode("utf-8")
    expected = load_experiment(config_path, content=projection_yaml)["config"]
    resume = (child / "reports/experiment.json").is_file()
    if resume and metadata(child)["experiment"]["config"] != expected:
        raise ValueError("Frozen DSH reference does not match the parent Train selection")
    tasks = projection["evaluation"]["benchmark"]["config"]["instances"]["test"]
    if (child / "run/archive.jsonl").is_file():
        from corsi.report.reporting import read_report

        view = read_report(child / "run")
        if any(e["evaluation_id"] == "frozen-test" and e.get("complete") for e in view["evaluations"]):
            return read_reference(child, tasks, **reference_options)
    if not resume:
        publish(root, "reports/dsh-reference.yaml", projection_yaml)
    command = [sys.executable, "-m", "corsi", "evaluate", "--output", str(child), "--format", "json"]
    command += ["--resume"] if resume else ["--config", str(config_path)]
    if offline:
        command.append("--offline")
    if dataset_cache is not None:
        command.extend(("--dataset-cache", str(Path(dataset_cache).resolve())))
    environment = child_environment()
    for key, target in zip(BROKER_REFERENCES, BROKER_ENV, strict=True):
        name = declaration.get(key)
        if name is None:
            environment.pop(target, None)
        else:
            if not os.environ.get(name):
                raise ValueError("DSH reference requires environment variable " + name)
            environment[target] = os.environ[name]
    asyncio.run(
        _evaluate(
            command,
            environment=environment,
            cwd=Path.cwd(),
            timeout=projection["loop"]["total_timeout"] + 300,
            cancelled=cancelled,
        )
    )
    return read_reference(child, tasks, **reference_options)


def prepare_source(root, config, *, dataset_cache, offline, cancelled):
    """Freeze the matching upstream release as an Optimize input outside the candidate."""
    declaration = config["trace_reference"]
    if "source" not in declaration:
        return None

    from corsi.harness.dsh.reference_source import freeze_reference_source

    variable = declaration["source"].get("checkout_env")
    checkout = os.environ.get(variable) if variable else None
    if checkout and not Path(checkout).is_absolute():
        raise ValueError(f"DSH reference source requires an absolute Git checkout in {variable}")
    destination = checked_path(root, "reports/dsh-source.json.gz", create_parents=True)
    cache = Path(dataset_cache).resolve() / "dsh-reference-source" if dataset_cache else None
    return freeze_reference_source(
        destination, checkout=checkout, source_cache=cache, offline=offline, cancelled=cancelled
    )


def bind_reference(plan, reference, *, cancelled, source=None):
    """Publish the exact reference in the Recipe before declaring it prepared."""
    from corsi.kernel.recipe import normalize_recipe

    for definition in (plan["profile"], plan["recipe"]):
        flow = definition["orchestrator"]
        operators = flow["operators"]
        operators["diagnose"]["config"]["reference"] = deepcopy(reference)
        if source is not None:
            operators["optimize"]["config"]["reference_source"] = deepcopy(source)
    plan["checked_recipe"] = normalize_recipe(plan["recipe"], base_dir=plan["base_dir"], cancelled=cancelled)
