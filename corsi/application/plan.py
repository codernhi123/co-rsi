# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only Recipe expansion, 8-item plan projection, and source provenance reporting."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path

from corsi.application.recipe.loader import infer_strategy, load_config
from corsi.application.recipe.scope import query_experiment_scope
from corsi.contracts.recipe import orchestrator_display_name
from corsi.orchestration.presets import preset_maturity
from corsi.orchestration.scope_limit import load_scope_limit
from corsi.substrate.process.pythonpath import WorkspaceImportScope, active_pythonpath_override
from corsi.substrate.storage.scope_guard import advisory_high_risk_editable_patterns

_MODEL_KEYS = (
    "client_provider",
    "api_key_env",
    "base_url_env",
    "api_base",
    "model_env",
    "model",
    "model_api",
    "max_tokens",
    "max_turns",
    "timeout",
    "reasoning_effort",
    "reasoning",
    "context_window",
)


def _model_summary(section: dict | None) -> dict:
    if not isinstance(section, dict):
        return {}
    source = section
    client = section.get("client")
    if isinstance(client, dict) and isinstance(client.get("config"), dict):
        source = client["config"]
    summary = {key: deepcopy(source[key]) for key in _MODEL_KEYS if key in source}
    if "model" not in summary and "model_env" not in summary and isinstance(section.get("model_name"), str):
        summary["model_name"] = section["model_name"]
    return summary


def _model_label(summary: dict | None) -> str:
    if not isinstance(summary, dict):
        return "-"
    return str(summary.get("model") or summary.get("model_env") or summary.get("model_name") or "-")


def _worker_models_summary(worker: dict | None) -> dict[str, dict]:
    if not isinstance(worker, dict):
        return {}
    models = worker.get("models")
    if not isinstance(models, dict):
        return {}
    return {str(name): _model_summary(cfg) for name, cfg in sorted(models.items()) if isinstance(cfg, dict)}


def _orchestrator_summary(orchestrator: dict, operators: dict, *, normal_endings=None) -> dict:
    is_custom = bool(orchestrator.get("module"))
    summary = {
        "use": orchestrator.get("use"),
        "display_name": orchestrator_display_name(orchestrator),
        "custom": is_custom,
        "config": deepcopy(orchestrator.get("config") or {}),
        "operators": deepcopy(operators),
    }
    if is_custom:
        summary["module"] = orchestrator["module"]
        summary["name"] = orchestrator.get("name")
    endings = orchestrator.get("normal_endings") if orchestrator.get("normal_endings") else normal_endings
    if endings:
        summary["normal_endings"] = list(endings)
    return summary


def _agent_plan_payload(loaded) -> dict:
    resolved = loaded.resolved
    config = deepcopy(loaded.config)
    with WorkspaceImportScope(active_pythonpath_override() or config.get("pythonpath") or ()):
        effective = query_experiment_scope(config, {})["selection"]
    preset_meta = resolved.get("preset") or {}
    orchestrator = config.get("orchestrator") or {}
    display_name = orchestrator_display_name(orchestrator)
    is_custom = bool(orchestrator.get("module"))
    strategy = preset_meta.get("strategy") or infer_strategy(orchestrator) or display_name
    preset_name = preset_meta.get("preset")
    maturity = (
        preset_meta.get("maturity")
        or (
            "Custom"
            if is_custom
            else (preset_maturity(strategy) if orchestrator.get("use") != "evaluation" else "GA")
        )
    )
    target = config.get("target") or {}
    runtime = target.get("runtime") or {}
    roles = resolved.get("roles") or {}
    target_role = roles.get("target") or {}
    worker_role = roles.get("worker") or {}
    benchmark = (config.get("evaluation") or {}).get("benchmark") or {}
    images = [img for img in (target_role.get("image"), worker_role.get("image")) if img]
    extra_normal_endings = None
    with WorkspaceImportScope(active_pythonpath_override() or config.get("pythonpath") or ()):
        scope_limit = load_scope_limit(orchestrator)
        if is_custom and not orchestrator.get("normal_endings"):
            from corsi.orchestration.assembly import load

            extra_normal_endings = list(getattr(load(orchestrator), "normal_endings", ()))

    algorithm = {
        "preset": preset_name,
        "strategy": strategy,
        "maturity": maturity,
    }
    high_risk_editable = list(advisory_high_risk_editable_patterns(effective["scope"]["editable"]))
    scope = {
        "editable": effective["scope"]["editable"],
        "readonly": effective["scope"]["readonly"],
        "no_access": effective["scope"]["no_access"],
        "scope_limit": scope_limit,
        "high_risk_editable": high_risk_editable,
    }
    evaluation = {
        "benchmark": benchmark.get("use") or benchmark.get("name"),
        "variant": benchmark.get("variant"),
        "profile": preset_meta.get("benchmark_profile"),
        "counts": (benchmark.get("config") or {}).get("counts"),
        "repetitions": (config.get("evaluation") or {}).get("repetitions", 1),
    }
    environment = {
        "harness": target.get("backend"),
        "execution": target_role.get("execution", "container" if runtime.get("container_image") else "process"),
        "images": list(dict.fromkeys(images)),
        "external_environment": target.get("environment"),
        "broker_required": bool(images),
    }
    model_and_budget = {
        "target_model": _model_summary(runtime),
        "worker_model": _model_summary(config.get("worker")),
        "loop": deepcopy(config.get("loop") or {}),
        "budget": deepcopy((config.get("loop") or {}).get("budget") or {}),
    }
    worker_models = _worker_models_summary(config.get("worker"))
    if worker_models:
        model_and_budget["worker_models"] = worker_models
    extra_roles = {}
    if worker_role:
        extra_roles["worker_backend"] = worker_role.get("backend")
        if worker_role.get("image"):
            extra_roles["worker_image"] = worker_role["image"]

    warnings = list(loaded.warnings)
    if high_risk_editable:
        warnings.append(
            "High-risk or broad editable scope patterns detected: " + ", ".join(high_risk_editable)
        )
    payload = {
        "status": "planned",
        "kind": "agent",
        "name": config.get("name", "unnamed"),
        "model_calls": 0,
        "algorithm": algorithm,
        "orchestrator": _orchestrator_summary(
            orchestrator,
            effective.get("operators") or orchestrator.get("operators") or {},
            normal_endings=extra_normal_endings,
        ),
        "target": {
            "kind": "agent",
            "backend": target.get("backend"),
            "resources": target.get("resources"),
            "runtime": deepcopy(runtime),
        },
        "scope": scope,
        "evaluation": evaluation,
        "environment": environment,
        "model_and_budget": model_and_budget,
        "provenance": dict(sorted(loaded.provenance.items())),
        "config": config,
        "effective": effective,
        "roles": roles,
        "sources": resolved.get("sources", []),
        "warnings": warnings,
        **extra_roles,
    }
    if config.get("pythonpath"):
        payload["pythonpath"] = list(config["pythonpath"])
    return payload


def _workspace_plan_payload(loaded) -> dict:
    config = deepcopy(loaded.config)
    orchestrator = config.get("orchestrator") or {}
    display_name = orchestrator_display_name(orchestrator)
    is_custom = bool(orchestrator.get("module"))
    use = orchestrator.get("use", "default") if not is_custom else None
    scope_cfg = config.get("scope") or {}
    editable = list(scope_cfg.get("editable") or [])
    high_risk_editable = list(advisory_high_risk_editable_patterns(editable))
    benchmark = (config.get("evaluation") or {}).get("benchmark") or {}
    extra_normal_endings = None
    with WorkspaceImportScope(active_pythonpath_override() or config.get("pythonpath") or ()):
        scope_limit = load_scope_limit(orchestrator)
        if is_custom and not orchestrator.get("normal_endings"):
            from corsi.orchestration.assembly import load

            extra_normal_endings = list(getattr(load(orchestrator), "normal_endings", ()))
    strategy = infer_strategy(orchestrator) or display_name
    warnings = list(loaded.warnings)
    if high_risk_editable:
        warnings.append(
            "High-risk or broad editable scope patterns detected: " + ", ".join(high_risk_editable)
        )

    payload = {
        "status": "planned",
        "kind": "workspace",
        "name": config.get("name", "unnamed"),
        "model_calls": 0,
        "algorithm": {
            "preset": None,
            "strategy": strategy,
            "maturity": "Custom" if is_custom else (preset_maturity(strategy) if use != "default" else "GA"),
        },
        "orchestrator": _orchestrator_summary(
            orchestrator,
            orchestrator.get("operators") or {},
            normal_endings=extra_normal_endings,
        ),
        "target": {
            "kind": "workspace",
            **deepcopy(config.get("target") or {}),
        },
        "scope": {
            "editable": editable,
            "readonly": list(scope_cfg.get("readonly") or []),
            "no_access": list(scope_cfg.get("no_access") or []),
            "scope_limit": scope_limit,
            "high_risk_editable": high_risk_editable,
        },
        "evaluation": {
            "benchmark": benchmark.get("use") or benchmark.get("name"),
            "variant": benchmark.get("variant"),
            "profile": None,
            "counts": (benchmark.get("config") or {}).get("counts"),
            "repetitions": (config.get("evaluation") or {}).get("repetitions", 1),
        },
        "environment": {
            "harness": None,
            "execution": "workspace",
            "images": [],
            "external_environment": None,
            "broker_required": False,
        },
        "model_and_budget": {
            "target_model": {},
            "worker_model": _model_summary(config.get("worker")),
            **(
                {"worker_models": _worker_models_summary(config.get("worker"))}
                if _worker_models_summary(config.get("worker"))
                else {}
            ),
            "loop": deepcopy(config.get("loop") or {}),
            "budget": deepcopy((config.get("loop") or {}).get("budget") or {}),
        },
        "provenance": dict(sorted(loaded.provenance.items())),
        "config": config,
        "warnings": warnings,
    }
    if config.get("pythonpath"):
        payload["pythonpath"] = list(config["pythonpath"])
    return payload


def build_plan(config_path: str | Path, *, content: bytes | str | None = None) -> dict:
    """Resolve any Agent or Workspace Recipe read-only into the 8-item plan view."""
    loaded = load_config(config_path, content=content, components=False)
    if loaded.kind == "agent":
        return _agent_plan_payload(loaded)
    return _workspace_plan_payload(loaded)


def format_plan_text(plan: dict) -> str:
    """Render the 8-section execution plan and field provenance cleanly for CLI output."""
    algo = plan["algorithm"]
    orch = plan["orchestrator"]
    target = plan["target"]
    scope = plan["scope"]
    evaluation = plan["evaluation"]
    env = plan["environment"]
    budget = plan["model_and_budget"]

    ops_summary = ", ".join(
        f"{stage}={val.get('use') or val.get('name')}" if isinstance(val, dict) else f"{stage}={val}"
        for stage, val in orch["operators"].items()
    )
    orch_label = orch.get("display_name") or orchestrator_display_name(orch)
    if orch.get("custom"):
        orch_label = f"{orch_label} [custom]"
    lines = [
        f"Plan: {plan['name']} ({plan['kind']})",
        f"1. Algorithm: {algo['strategy']} (preset={algo['preset'] or 'custom'}, maturity={algo['maturity']})",
        f"2. Orchestrator: {orch_label} | operators: {ops_summary or 'none'}",
        f"3. Target: kind={target['kind']}, backend={target.get('backend') or 'workspace'}, "
        f"resources={target.get('resources') or 'default'}",
        f"4. Scope: editable={scope['editable']}, readonly={scope['readonly']}, limit={scope['scope_limit']}",
        f"5. Evaluation: benchmark={evaluation['benchmark']}, variant={evaluation['variant']}, "
        f"profile={evaluation['profile']}, counts={evaluation['counts']}",
        f"6. Environment: execution={env['execution']}, images={env['images'] or ['local']}, "
        f"broker_required={env['broker_required']}",
        f"7. Model & Budget: target={_model_label(budget['target_model'])}, "
        f"worker={_model_label(budget['worker_model'])}, "
        + (
            "worker_models=["
            + ", ".join(f"{name}={_model_label(cfg)}" for name, cfg in budget["worker_models"].items())
            + "], "
            if budget.get("worker_models")
            else ""
        )
        + f"max_attempts={budget['loop'].get('max_attempts')}, "
        f"budget={budget['budget'] or 'unlimited'}",
        "8. Field Provenance:",
    ]
    if plan.get("pythonpath"):
        lines.insert(3, f"   pythonpath: {plan['pythonpath']}")
    for path, source in plan["provenance"].items():
        lines.append(f"   - {path}: {source}")
    lines.append("Model calls: 0")
    return "\n".join(lines)
