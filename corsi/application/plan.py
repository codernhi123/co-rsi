# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only Recipe expansion, 8-item plan projection, and source provenance reporting."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

from corsi.application.recipe.loader import ConfigLoadError, infer_strategy, load_config
from corsi.application.recipe.scope import query_experiment_scope
from corsi.contracts.recipe import orchestrator_display_name
from corsi.orchestration.presets import preset_maturity
from corsi.orchestration.scope_limit import load_scope_limit
from corsi.substrate.process.pythonpath import WorkspaceImportScope, active_pythonpath_override
from corsi.substrate.storage.scope_guard import advisory_high_risk_editable_patterns
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

_MODEL_KEYS = (
    "client_provider",
    "api_key_env",
    "api_base_env",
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


def _review_model_label(summary: dict | None) -> str | None:
    if not isinstance(summary, dict):
        return None
    value = summary.get("model") or summary.get("model_env") or summary.get("model_name")
    return str(value) if value else None


def review_sections(plan):
    """Project the eight review sections without returning runtime credentials."""
    fields = {
        "algorithm": ("strategy", "preset", "maturity"),
        "orchestrator": ("use", "display_name", "custom"),
        "target": ("kind", "backend"),
        "scope": ("editable", "readonly", "scope_limit"),
        "evaluation": ("benchmark", "variant", "counts"),
        "environment": ("execution", "images", "broker_required"),
    }
    summary = {key: {field: plan[key].get(field) for field in names} for key, names in fields.items()}
    budget = plan["model_and_budget"]
    model_budget: dict[str, Any] = {
        "target": _review_model_label(budget["target_model"]),
        "worker": _review_model_label(budget["worker_model"]),
        "max_attempts": budget["loop"].get("max_attempts"),
        "budget": {k: v for k, v in budget["budget"].items() if type(v) in (int, float)},
    }
    worker_models = budget.get("worker_models")
    if isinstance(worker_models, dict) and worker_models:
        model_budget["worker_models"] = {
            str(name): _review_model_label(cfg) for name, cfg in sorted(worker_models.items()) if isinstance(cfg, dict)
        }
    summary["model_and_budget"] = model_budget
    summary["provenance"] = {"field_count": len(plan["provenance"])}
    return summary


def _should_prepend_package_parent(package_parent: Path, python_executable: str | None) -> bool:
    if python_executable is not None:
        resolved_py = shutil.which(python_executable) or python_executable
        try:
            same_python = os.path.normpath(os.path.abspath(resolved_py)) == os.path.normpath(
                os.path.abspath(sys.executable)
            )
        except OSError:
            same_python = False
        if not same_python:
            return False
    if any(part in {"site-packages", "dist-packages"} for part in package_parent.parts):
        return False
    return (package_parent / "pyproject.toml").is_file()


def preview_plan_isolated(
    config_path: str | Path,
    *,
    content: bytes | str | None = None,
    timeout_seconds: float = 30.0,
    python_executable: str | None = None,
) -> dict[str, Any]:
    """Expand a Recipe plan inside a short-lived subprocess to isolate parent imports."""
    resolved_path = Path(config_path).expanduser().resolve()
    cmd = [
        python_executable or sys.executable,
        "-m",
        "corsi.application.plan_worker",
        "--config",
        str(resolved_path),
    ]
    content_bytes: bytes | None = None
    if content is not None:
        cmd.append("--content-stdin")
        content_bytes = content.encode("utf-8") if isinstance(content, str) else bytes(content)

    package_parent_path = Path(__file__).resolve().parents[2]
    env = dict(os.environ)
    if _should_prepend_package_parent(package_parent_path, python_executable):
        package_parent = str(package_parent_path)
        existing_pythonpath = env.get("PYTHONPATH", "")
        path_parts = [part for part in existing_pythonpath.split(os.pathsep) if part]
        if package_parent not in path_parts:
            env["PYTHONPATH"] = os.pathsep.join([package_parent, *path_parts])

    try:
        proc = subprocess.run(
            cmd,
            input=content_bytes,
            capture_output=True,
            timeout=timeout_seconds,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ConfigLoadError(
            f"Isolated plan preview timed out after {timeout_seconds}s for {resolved_path}"
        ) from exc
    except OSError as exc:
        safe_exc = redact_text(str(exc), secrets_from())
        raise ConfigLoadError(f"Isolated plan preview could not start worker for {resolved_path}: {safe_exc}") from exc

    stdout_text = (proc.stdout or b"").decode("utf-8", errors="replace").strip()
    stderr_text = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
    safe_stderr = redact_text(stderr_text, secrets_from()) if stderr_text else ""
    stderr_snippet = f" | stderr: {safe_stderr[-500:]}" if safe_stderr else ""

    if not stdout_text:
        raise ConfigLoadError(
            f"Isolated plan preview produced no JSON output (exit={proc.returncode}){stderr_snippet}"
        )
    try:
        payload = json.loads(stdout_text)
    except ValueError as exc:
        raise ConfigLoadError(
            f"Isolated plan preview returned malformed JSON (exit={proc.returncode}): {exc}{stderr_snippet}"
        ) from exc

    if not isinstance(payload, dict):
        raise ConfigLoadError(f"Isolated plan preview returned unexpected payload type{stderr_snippet}")
    if not payload.get("ok"):
        error_type = payload.get("error_type") or "Error"
        error_message = redact_text(str(payload.get("error") or "Unknown error"), secrets_from())
        raise ConfigLoadError(f"Isolated plan preview failed ({error_type}): {error_message}{stderr_snippet}")

    plan = payload.get("plan")
    config_sha256 = payload.get("config_sha256")
    if not isinstance(plan, dict) or not isinstance(config_sha256, str):
        raise ConfigLoadError(f"Isolated plan preview returned incomplete result{stderr_snippet}")

    return {
        "plan": plan,
        "config_sha256": config_sha256,
        "warnings": list(plan.get("warnings") or []),
    }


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
