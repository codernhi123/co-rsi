# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared read-only diagnostics and explicitly authorized probes (S_20)."""

import os  # noqa: F401
import shutil  # noqa: F401
import sys  # noqa: F401
from pathlib import Path

from corsi.kernel.dispatch.preflight import environment_checks as environment_checks
from corsi.kernel.dispatch.preflight import input_resource_checks as input_resource_checks
from corsi.substrate.diagnostics import (
    PreflightError as PreflightError,
)
from corsi.substrate.diagnostics import (
    check as check,
)
from corsi.substrate.diagnostics import (
    failed as failed,
)
from corsi.substrate.diagnostics import (
    host_checks as host_checks,
)
from corsi.substrate.diagnostics import (
    is_wsl2 as is_wsl2,
)
from corsi.substrate.diagnostics import (
    nodes as nodes,
)
from corsi.substrate.diagnostics import (
    workspace_eol_check as workspace_eol_check,
)
from corsi.substrate.diagnostics import (
    wsl2_filesystem_check as wsl2_filesystem_check,
)


def diagnose(
    *,
    config=None,
    recipe=None,
    experiment=None,
    active=False,
    components=False,
    deep=False,
    probe_model=False,
    image=None,
    model_ref=None,
    run_dir=None,
    offline=False,
    dataset_cache=None,
    cancelled=lambda: False,
):
    checks = host_checks()
    if (Path.cwd() / ".gitattributes").is_file():
        checks.append(workspace_eol_check(Path.cwd()))
    resolved_config = resolved = None
    plan = None
    input_source = config or experiment or recipe
    base_dir = Path(input_source).resolve().parent if input_source else Path.cwd()
    try:
        if input_source:
            import yaml

            from corsi.application.recipe.loader import ConfigLoadError, detect_config_kind_from_path

            detected = None
            try:
                detected = detect_config_kind_from_path(input_source)
            except (ConfigLoadError, OSError, yaml.YAMLError, ValueError):
                if config is not None:
                    raise
            if detected == "workspace" or (detected is None and recipe):
                from corsi.application.experiment import _config_path
                from corsi.kernel.recipe import load_recipe

                resolved_path = _config_path(input_source)
                base_dir = resolved_path.resolve().parent
                resolved = load_recipe(resolved_path, components=False)
            else:
                from corsi.application.experiment import plan_experiment

                plan = plan_experiment(input_source, Path(run_dir or Path.cwd() / "doctor-plan") / "input")
                base_dir = Path(plan["base_dir"])
                from corsi.kernel.recipe import normalize_recipe

                resolved = normalize_recipe(plan["recipe"], base_dir=plan["base_dir"], components=False)
        if resolved is not None:
            resolved_config = resolved.config
            checks.append(
                check(
                    "config.data",
                    "pass",
                    "Input structure and resource plan are valid",
                    kind="configuration",
                )
            )
        else:
            checks.append(
                check(
                    "config.data",
                    "skip",
                    "Supply --config, --recipe or --experiment for configuration checks",
                    required=False,
                )
            )
    except Exception as exc:
        from corsi.application.experiment import ExperimentError, MissingManagedEnvironment
        from corsi.application.recipe.loader import ConfigLoadError
        from corsi.kernel.recipe import RecipeError

        reason = (
            str(exc)
            if isinstance(exc, (RecipeError, MissingManagedEnvironment, ExperimentError, ConfigLoadError))
            else f"Invalid input ({type(exc).__name__})"
        )
        checks.append(
            check(
                "config.data",
                "fail",
                reason,
                kind="configuration",
                remediation="Correct the input fields",
            )
        )
    scope_ok = not failed(checks[:2])
    if active or components:
        missing_config = input_source is not None and resolved_config is None
        if not scope_ok or missing_config:
            checks.append(
                check(
                    "process.scope",
                    "blocked",
                    "Self-check prerequisites failed",
                    blocked_by=["config.data" if resolved_config is None and input_source else "host.python"],
                    mode="active",
                )
            )
            scope_ok = False
        elif components and resolved_config is not None:
            # normalize_recipe performs the self-check directly before imports.
            try:
                from corsi.kernel.recipe import normalize_recipe

                # The static pass already resolved method-owned bindings. Recheck
                # that frozen configuration rather than treating its fixed Gate
                # as a user override on this second normalization pass.
                resolved = normalize_recipe(resolved_config, base_dir=base_dir, cancelled=cancelled, frozen=True)
                resolved_config = resolved.config
                checks.append(check("process.scope", "pass", "Active scope self-check completed", mode="active"))
                checks.append(
                    check(
                        "config.components",
                        "pass",
                        "Selected component contracts checked",
                        kind="configuration",
                    )
                )
            except Exception as exc:
                from corsi.kernel.recipe import RecipeError

                is_config = isinstance(exc, RecipeError)
                checks.append(
                    check(
                        "process.scope",
                        "pass" if is_config else "skip" if isinstance(exc, InterruptedError) else "fail",
                        "Self-check completed" if is_config else f"Scope check failed ({type(exc).__name__})",
                        mode="active",
                    )
                )
                checks.append(
                    check(
                        "config.components",
                        "fail" if is_config else "skip" if isinstance(exc, InterruptedError) else "blocked",
                        str(exc),
                        kind="configuration" if is_config else "environment",
                        blocked_by=[] if is_config or isinstance(exc, InterruptedError) else ["process.scope"],
                    )
                )
                scope_ok = False
        else:
            try:
                from corsi.kernel.dispatch.preflight import scope_self_check

                evidence = scope_self_check(cancelled=cancelled)
                checks.append(
                    check(
                        "process.scope",
                        "pass",
                        "Active scope self-check completed",
                        mode="active",
                        evidence=evidence,
                    )
                )
            except Exception as exc:
                checks.append(
                    check(
                        "process.scope",
                        "skip" if isinstance(exc, InterruptedError) else "fail",
                        str(exc),
                        mode="active",
                        remediation="Inspect retained scope evidence before retrying",
                    )
                )
                scope_ok = False
    else:
        checks.append(
            check(
                "process.scope",
                "skip",
                "Active self-check not requested",
                required=False,
                mode="active",
            )
        )
    if not any(c["id"] == "config.components" for c in checks):
        checks.append(
            check(
                "config.components",
                "blocked" if components and resolved_config is not None and not scope_ok else "skip",
                "Component checks not performed",
                required=components and resolved_config is not None,
                blocked_by=["process.scope"] if components and not scope_ok else [],
            )
        )
    if resolved_config is not None:
        from corsi.substrate.configuration import dedupe_warnings, format_warning

        config_warnings = dedupe_warnings(
            [
                *(plan.get("warnings", ()) if plan else ()),
                *(resolved.warnings if resolved is not None else ()),
            ]
        )
        for index, item in enumerate(config_warnings):
            message = format_warning(item, include_level=False)
            checks.append(
                check(
                    f"config.warning.{index}",
                    "warn",
                    message,
                    kind="configuration",
                    required=False,
                )
            )
        checks.extend(
            environment_checks(
                resolved_config,
                run_dir=run_dir,
                planned=plan is not None,
                offline=offline,
                dataset_cache=dataset_cache,
                data_plan=plan["data_plan"] if plan else None,
                base_dir=base_dir,
                include_host=False,
                input_resources=resolved.input_resources,
                generated_resources=plan.get("generated_resources", ()) if plan else (),
            )
        )
        from corsi.application.broker_environment import model_call_cap, readiness

        experiment_config = plan["resolved"]["config"] if plan else {}
        broker_config = experiment_config.get("broker", {})
        with model_call_cap(broker_config.get("max_calls")):
            broker = (
                readiness(
                    resolved.execution_config,
                    offline=offline,
                    cancelled=cancelled,
                    experiment=experiment_config,
                    dataset_cache=dataset_cache,
                )
                if scope_ok
                else []
            )
        if broker:
            for item in checks:
                if item["id"] == "container.runtime" and item["reason"] == (
                    "Broker connection and image availability are not verified"
                ):
                    item.update(status="skip", required=False, reason="See broker.readiness", remediation="")
            checks.extend(broker)
        if plan is not None and scope_ok:
            from corsi.adapters.benchmark.lifecycle import benchmark_broker_readiness

            checks.extend(benchmark_broker_readiness(plan["resolved"]["config"]))
    else:
        for name in (
            "container.runtime",
            "data.cache",
            "input.resources",
            "model.credentials",
            "model.prices",
            "run.directory",
            "agent.backend",
        ):
            checks.append(
                check(
                    name,
                    "blocked" if input_source else "skip",
                    "Configuration unavailable",
                    required=bool(input_source),
                    blocked_by=["config.data"] if input_source else [],
                )
            )
    from corsi.application.doctor_probes import active_probes

    checks.extend(
        active_probes(
            resolved_config,
            deep=deep,
            probe_model=probe_model,
            image=image,
            model_ref=model_ref,
            cancelled=cancelled,
        )
    )
    return dict(schema_version=1, operation="doctor", checks=checks, cancelled=cancelled())
