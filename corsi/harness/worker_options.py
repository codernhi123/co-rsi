# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resolve native Worker capabilities and operation budgets."""

from corsi.contracts.methods import is_liteagent_editor as is_liteagent_editor
from corsi.harness.registry import harness
from corsi.substrate.configuration import integer, number

OPERATIONS = ("ask", "edit")
WORKER_SOURCES = ("static", "candidate_snapshot")


def ahe_edit_budgets(options):
    if options.get("backend", "liteagent") != "liteagent" or "edit" not in options.get("operations", OPERATIONS):
        raise ValueError("AHE built-in editor requires a LiteAgent Worker with edit enabled")
    return dict(
        edit_max_turns=options.get("edit_max_turns", 30),
        edit_timeout=options.get("edit_timeout", 1200),
    )


def normalize_worker(config, normalize):
    options = dict(config)
    source = options.pop("source", "static")
    if source not in WORKER_SOURCES:
        raise ValueError("Worker source must be 'static' or 'candidate_snapshot'")
    worker_entry = options.pop("worker_entry", None)
    stripped_entry = None
    if worker_entry is not None:
        if not isinstance(worker_entry, str) or not worker_entry.strip():
            raise ValueError("worker_entry must be a nonempty entry path")
        if source != "candidate_snapshot":
            raise ValueError("worker_entry requires source='candidate_snapshot'")
        stripped_entry = worker_entry.strip()
    supported = OPERATIONS if harness(options.get("backend", "liteagent")).worker else ()
    operations = options.pop("operations", list(supported))
    invalid = "Worker operations must be unique operations supported by its Harness"
    if not isinstance(operations, list) or not operations:
        raise ValueError(invalid)
    unsupported = any(operation not in supported for operation in operations)
    if unsupported or len(set(operations)) != len(operations):
        raise ValueError(invalid)
    if source == "candidate_snapshot" and "edit" not in operations:
        raise ValueError("Candidate snapshot Worker requires the edit operation")
    edit_budget_fields = ("edit_max_turns", "edit_timeout")
    overrides = {key: options.pop(key) for key in edit_budget_fields if key in options}
    if overrides and "edit" not in operations:
        raise ValueError("Edit budgets require the edit operation")
    if "edit_max_turns" in overrides:
        integer(overrides["edit_max_turns"], "edit_max_turns", 1)
    if "edit_timeout" in overrides:
        number(overrides["edit_timeout"], "edit_timeout")
    normalized = normalize(options)
    if "edit_max_turns" in overrides and "max_turns" not in normalized:
        raise ValueError("Selected Worker uses its native loop without a turn budget")
    result = dict(normalized, operations=operations, **overrides)
    if source == "candidate_snapshot":
        result["source"] = source
        if stripped_entry is not None:
            result["worker_entry"] = stripped_entry
    return result


def operation_config(config, operation):
    if operation == "workspace_turn":
        if config["backend"] == "liteagent" and "edit" in config["operations"] and not config.get("container_image"):
            return config
        raise ValueError("Bounded workspace turns require a process LiteAgent Worker with edit enabled")
    if operation not in config["operations"]:
        raise ValueError(f"Worker operation {operation!r} is unavailable")
    if operation != "edit":
        return config
    return dict(
        config,
        **({"max_turns": config["edit_max_turns"]} if "edit_max_turns" in config else {}),
        timeout=config.get("edit_timeout", config["timeout"]),
    )


def configure_recipe_editor(recipe, operators):
    """Apply the built-in editor's Worker defaults to a direct Recipe."""
    worker = recipe.get("worker")
    client = worker.get("client") if isinstance(worker, dict) else None
    optimize = operators.get("optimize")
    if not isinstance(client, dict):
        return
    if (client.get("module"), client.get("name")) != ("corsi.adapters.worker.client", "AgentClient"):
        return
    if not isinstance(optimize, dict) or not is_liteagent_editor(optimize):
        return
    options = client.get("config", {})
    if isinstance(options, dict):
        client["config"] = dict(options, **ahe_edit_budgets(options))
