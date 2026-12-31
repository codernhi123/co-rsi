# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared read-only diagnostics and explicitly authorized probes (S_20)."""

import importlib.util
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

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
from corsi.substrate.process.node_runtime import (
    MIN_NODE_VERSION,
    node_version_satisfies,
    read_node_version,
    resolve_node_executable,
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


def _normalize_platform(raw_platform: str | None = None) -> str:
    value = (sys.platform if raw_platform is None else raw_platform).lower()
    if value.startswith("linux"):
        return "linux"
    if value.startswith("darwin"):
        return "darwin"
    if value.startswith("win"):
        return "win32"
    return value


def _parse_version_tuple(raw: str) -> tuple[int, ...] | None:
    text = str(raw).strip()
    if not text:
        return None
    parts: list[int] = []
    for token in text.split("."):
        if not token or not token.isascii() or not token.isdigit():
            return None
        parts.append(int(token))
    return tuple(parts)


def _normalize_arch(raw_machine: str | None = None) -> str:
    value = (platform.machine() if raw_machine is None else raw_machine).lower()
    if value in ("arm64", "aarch64"):
        return "arm64"
    if value in ("amd64", "x86_64"):
        return "amd64"
    return value


def _resolve_file_exists_paths(rel_path: str, base: Path, example_path: str | None) -> list[Path]:
    candidate = Path(rel_path)
    if candidate.is_absolute():
        return [candidate]
    targets = [base / candidate]
    if example_path:
        prefix = str(example_path).rstrip("/") + "/"
        normalized_rel = rel_path.replace("\\", "/")
        if normalized_rel.startswith(prefix):
            stripped = normalized_rel.removeprefix(prefix)
            if stripped:
                targets.append(base / stripped)
    return targets


def _check_jiuwenswarm_ready(active_env: dict[str, str]) -> tuple[bool, str, dict[str, Any]]:
    from corsi.harness.runtime.jiuwenswarm import resolve_managed_bin_dir

    pinned = active_env.get("CORSI_JIUWENSWARM_BIN_DIR")
    if pinned:
        directory = Path(pinned)
        if not directory.is_absolute() or directory.name != "bin":
            return False, "CORSI_JIUWENSWARM_BIN_DIR must be an absolute bin directory", {"harness": "jiuwenswarm"}
        app_bin = directory / "jiuwenswarm-app"
        acp_bin = directory / "jiuwenswarm-acp"
        missing = [
            name
            for name, path in (("jiuwenswarm-app", app_bin), ("jiuwenswarm-acp", acp_bin))
            if not path.is_file() or not os.access(path, os.X_OK)
        ]
        if missing:
            return (
                False,
                f"JiuwenSwarm executables missing in CORSI_JIUWENSWARM_BIN_DIR: {', '.join(missing)}",
                {"harness": "jiuwenswarm", "bin_dir": str(directory), "missing": missing},
            )
        return (
            True,
            "JiuwenSwarm runtime ready (CORSI_JIUWENSWARM_BIN_DIR)",
            {"harness": "jiuwenswarm", "app": str(app_bin), "acp": str(acp_bin)},
        )

    managed_root = active_env.get("CORSI_JIUWENSWARM_ENV") or active_env.get("CORSI_JIUWEN_BACKEND")
    if managed_root:
        bin_dir = resolve_managed_bin_dir(environment=managed_root)
        if bin_dir is not None:
            app_bin = bin_dir / "jiuwenswarm-app"
            acp_bin = bin_dir / "jiuwenswarm-acp"
            missing = [
                name
                for name, path in (("jiuwenswarm-app", app_bin), ("jiuwenswarm-acp", acp_bin))
                if not path.is_file() or not os.access(path, os.X_OK)
            ]
            if not missing:
                return (
                    True,
                    "JiuwenSwarm runtime ready (managed environment)",
                    {"harness": "jiuwenswarm", "app": str(app_bin), "acp": str(acp_bin)},
                )
            return (
                False,
                f"JiuwenSwarm executables missing in managed environment: {', '.join(missing)}",
                {"harness": "jiuwenswarm", "bin_dir": str(bin_dir), "missing": missing},
            )

    search_path = active_env.get("PATH")
    app_found = (
        shutil.which("jiuwenswarm-app")
        if search_path is None
        else shutil.which("jiuwenswarm-app", path=search_path)
    )
    acp_found = (
        shutil.which("jiuwenswarm-acp")
        if search_path is None
        else shutil.which("jiuwenswarm-acp", path=search_path)
    )
    missing_on_path = [
        name for name, found in (("jiuwenswarm-app", app_found), ("jiuwenswarm-acp", acp_found)) if not found
    ]
    if missing_on_path:
        return (
            False,
            f"JiuwenSwarm runtime not ready (missing {', '.join(missing_on_path)})",
            {"harness": "jiuwenswarm", "missing": missing_on_path},
        )
    return (
        True,
        "JiuwenSwarm runtime ready",
        {"harness": "jiuwenswarm", "app": app_found, "acp": acp_found},
    )


def _evaluate_probe(
    probe: dict[str, Any],
    *,
    base: Path,
    readiness_tier: str | None,
    active_env: dict[str, str],
    example_path: str | None = None,
) -> dict[str, Any]:
    kind = probe.get("kind")
    optional = bool(probe.get("optional", False))
    missing_status = "warn" if optional else "fail"
    required = not optional

    if kind == "python_version":
        min_ver = str(probe.get("min_version") or "").strip()
        current_tuple = tuple(sys.version_info[:3])
        current_str = ".".join(str(part) for part in current_tuple)
        if not min_ver:
            return check(
                "probe.python_version.any",
                "pass",
                f"Python {current_str} detected",
                required=required,
                evidence={"current": current_str, "min_version": min_ver},
            )
        target_tuple = _parse_version_tuple(min_ver)
        if target_tuple is None:
            return check(
                f"probe.python_version.{min_ver}",
                missing_status,
                f"Invalid min_version requirement: {min_ver!r}",
                required=required,
                evidence={"current": current_str, "min_version": min_ver},
            )
        width = max(len(current_tuple), len(target_tuple))
        padded_current = current_tuple + (0,) * (width - len(current_tuple))
        padded_target = target_tuple + (0,) * (width - len(target_tuple))
        ok = padded_current >= padded_target
        message = (
            f"Python {current_str} satisfies >= {min_ver}"
            if ok
            else f"Python {current_str} is below required {min_ver}"
        )
        return check(
            f"probe.python_version.{min_ver}",
            "pass" if ok else missing_status,
            message,
            required=required,
            evidence={"current": current_str, "min_version": min_ver},
        )

    if kind == "binary":
        name = str(probe.get("name") or "").strip()
        min_version = str(probe.get("min_version") or "").strip()
        if name == "node":
            found = resolve_node_executable()
        else:
            found = shutil.which(name) if name else None
        if not found:
            return check(
                f"probe.binary.{name}",
                missing_status,
                (
                    f"Node.js not found. Install system node (>={MIN_NODE_VERSION}), set CORSI_NODE, "
                    "or run: pip install 'corsi[games]'."
                )
                if name == "node"
                else f"Required binary not found on PATH: {name}",
                required=required,
                evidence={"binary": name},
            )
        if name == "node" and min_version:
            current_tuple = read_node_version(found)
            current_str = ".".join(str(part) for part in current_tuple) if current_tuple else None
            if not node_version_satisfies(current_tuple, min_version):
                detail = (
                    f"Node.js {current_str} is below required >= {min_version} (--permission required)"
                    if current_str
                    else f"Unable to determine Node.js version (requires >= {min_version} for --permission)"
                )
                return check(
                    "probe.binary.node",
                    missing_status,
                    detail,
                    required=required,
                    evidence={
                        "binary": name,
                        "path": found,
                        "current": current_str,
                        "min_version": min_version,
                    },
                )
            return check(
                "probe.binary.node",
                "pass",
                f"Node.js {current_str} satisfies >= {min_version}",
                required=required,
                evidence={
                    "binary": name,
                    "path": found,
                    "current": current_str,
                    "min_version": min_version,
                },
            )
        if name == "docker" and readiness_tier == "container_image":
            try:
                proc = subprocess.run(
                    [found, "info", "--format", "{{.ServerVersion}}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                return check(
                    "probe.binary.docker",
                    missing_status,
                    f"Docker daemon check failed ({type(exc).__name__})",
                    required=required,
                    evidence={"binary": name, "path": found},
                )
            server_version = (proc.stdout or "").strip()
            if proc.returncode != 0 or not server_version:
                return check(
                    "probe.binary.docker",
                    missing_status,
                    "Docker binary found but daemon is unavailable",
                    required=required,
                    evidence={"binary": name, "path": found},
                )
            return check(
                "probe.binary.docker",
                "pass",
                f"Docker daemon reachable ({server_version})",
                required=required,
                evidence={"binary": name, "path": found, "server_version": server_version},
            )
        return check(
            f"probe.binary.{name}",
            "pass",
            f"Binary found: {name}",
            required=required,
            evidence={"binary": name, "path": found},
        )

    if kind == "docker_image":
        arch_images = probe.get("arch_images")
        if isinstance(arch_images, dict) and arch_images:
            host_arch = _normalize_arch()
            mapped = arch_images.get(host_arch)
            image = str(mapped or "").strip()
            if not image:
                return check(
                    f"probe.docker_image.{host_arch}",
                    missing_status,
                    f"No pinned docker image defined for host architecture {host_arch!r}",
                    required=required,
                    evidence={"arch": host_arch, "arch_images": dict(arch_images)},
                    remediation="Run on a supported architecture or specify the pinned digest image.",
                )
        else:
            image = str(probe.get("image") or "").strip()
        if not image or image.startswith("-"):
            return check(
                f"probe.docker_image.{image}",
                missing_status,
                f"Invalid docker image reference: {image!r}",
                required=required,
                evidence={"image": image},
                remediation="Specify a valid local Docker image tag.",
            )
        found = shutil.which("docker")
        if not found:
            return check(
                f"probe.docker_image.{image}",
                missing_status,
                f"Docker binary not found; cannot inspect image: {image}",
                required=required,
                evidence={"image": image},
                remediation=f"Install Docker and build or pull image: {image}",
            )
        try:
            proc = subprocess.run(
                [found, "image", "inspect", image],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return check(
                f"probe.docker_image.{image}",
                missing_status,
                f"Docker image inspect failed for {image} ({type(exc).__name__})",
                required=required,
                evidence={"image": image, "path": found},
                remediation=f"Ensure Docker daemon is running and image exists locally: {image}",
            )
        if proc.returncode != 0:
            return check(
                f"probe.docker_image.{image}",
                missing_status,
                f"Docker image not found locally: {image}",
                required=required,
                evidence={"image": image, "path": found},
                remediation=f"Build or pull the required Docker image: {image}",
            )
        return check(
            f"probe.docker_image.{image}",
            "pass",
            f"Docker image available: {image}",
            required=required,
            evidence={"image": image, "path": found},
        )

    if kind == "harness_ready":
        harness = str(probe.get("harness") or "").strip()
        if harness == "jiuwenswarm":
            ok, message, evidence = _check_jiuwenswarm_ready(active_env)
            return check(
                "probe.harness_ready.jiuwenswarm",
                "pass" if ok else missing_status,
                message,
                required=required,
                evidence=evidence,
            )
        return check(
            f"probe.harness_ready.{harness}",
            missing_status,
            f"Unsupported harness readiness probe: {harness!r}",
            required=required,
            evidence={"harness": harness},
        )

    if kind == "env_path_exists":
        var = str(probe.get("var") or "").strip()
        path_kind = str(probe.get("path_kind") or "any").strip()
        raw_value = str(active_env.get(var) or "").strip() if var else ""
        if not raw_value:
            return check(
                f"probe.env_path_exists.{var}",
                missing_status,
                f"Environment variable missing: {var}",
                required=required,
                evidence={"var": var, "path_kind": path_kind},
            )
        expanded = Path(raw_value).expanduser()
        target = expanded if expanded.is_absolute() else (base / expanded)
        if path_kind == "file":
            ok = target.is_file()
        elif path_kind == "dir":
            ok = target.is_dir()
        else:
            ok = target.exists()
        if ok:
            return check(
                f"probe.env_path_exists.{var}",
                "pass",
                f"Environment path exists ({var}): {raw_value}",
                required=required,
                evidence={"var": var, "path": raw_value, "path_kind": path_kind},
            )
        return check(
            f"probe.env_path_exists.{var}",
            missing_status,
            f"Environment path missing or wrong type ({var}, expected {path_kind}): {raw_value}",
            required=required,
            evidence={"var": var, "path": raw_value, "path_kind": path_kind},
        )

    if kind == "python_module":
        module = str(probe.get("module") or "").strip()
        try:
            spec = importlib.util.find_spec(module) if module else None
        except (ImportError, ValueError):
            spec = None
        if spec is not None:
            return check(
                f"probe.python_module.{module}",
                "pass",
                f"Python module available: {module}",
                required=required,
                evidence={"module": module},
            )
        return check(
            f"probe.python_module.{module}",
            missing_status,
            f"Python module not found: {module}",
            required=required,
            evidence={"module": module},
        )

    if kind == "env":
        var = str(probe.get("var") or "").strip()
        present = bool(active_env.get(var)) if var else False
        return check(
            f"probe.env.{var}",
            "pass" if present else missing_status,
            f"Environment variable set: {var}" if present else f"Environment variable missing: {var}",
            required=required,
            evidence={"var": var},
        )

    if kind == "file_exists":
        rel_path = str(probe.get("path") or "").strip()
        targets = _resolve_file_exists_paths(rel_path, base, example_path) if rel_path else []
        present = any(target.exists() for target in targets)
        return check(
            f"probe.file_exists.{rel_path}",
            "pass" if present else missing_status,
            f"Required path exists: {rel_path}" if present else f"Required path missing: {rel_path}",
            required=required,
            evidence={"path": rel_path},
        )

    return check(
        f"probe.unknown.{kind}",
        "warn",
        f"Unknown preflight probe kind: {kind}",
        required=False,
    )


def _resolve_preflight_mode(
    entry: dict[str, Any],
    example_id: str,
    execution_mode: str | None,
) -> tuple[str | None, dict[str, Any], list[str]]:
    default_mode = entry.get("default_execution_mode")
    raw_modes = entry.get("execution_modes")
    if isinstance(raw_modes, dict) and raw_modes:
        available = list(raw_modes.keys())
        selected = execution_mode or default_mode or available[0]
        if selected not in raw_modes or not isinstance(raw_modes[selected], dict):
            allowed = ", ".join(available)
            raise ValueError(
                f"Unknown execution_mode {selected!r} for example {example_id!r} (available: {allowed})"
            )
        effective = dict(entry)
        mode_cfg = raw_modes[selected]
        for field in (
            "readiness_tier",
            "supported_platforms",
            "preflight_probes",
            "recipe",
            "dockerfile",
            "runtime_image",
            "setup_command",
            "notices",
            "runnable_mode",
        ):
            if field in mode_cfg:
                effective[field] = mode_cfg[field]
        return selected, effective, available
    selected = execution_mode or default_mode
    available = [default_mode] if isinstance(default_mode, str) and default_mode else []
    if execution_mode is not None and execution_mode != default_mode:
        allowed = ", ".join(available) or "none"
        raise ValueError(
            f"Unknown execution_mode {execution_mode!r} for example {example_id!r} (available: {allowed})"
        )
    return selected, entry, available


def preflight_example(
    example_id: str,
    *,
    execution_mode: str | None = None,
    root: str | Path | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run strictly read-only readiness probes for one cataloged example."""
    from corsi.application.catalog.catalog import get_example

    entry = get_example(example_id, root=root)
    return preflight_entry(example_id, entry, execution_mode=execution_mode, root=root, env=env)


def preflight_entry(example_id, entry, *, execution_mode=None, root=None, env=None, binary_cache=None):
    """Run the same probes for a host that already loaded its official catalog."""
    base = Path(root).resolve() if root is not None else Path.cwd().resolve()
    selected_mode, effective, available_modes = _resolve_preflight_mode(entry, example_id, execution_mode)
    tier = effective.get("readiness_tier")
    default_mode = entry.get("default_execution_mode")
    example_path = effective.get("path") or entry.get("path")
    runnable_mode = str(effective.get("runnable_mode") or "recipe")
    notices = [str(item) for item in (effective.get("notices") or []) if str(item).strip()]
    supported_platforms = list(effective.get("supported_platforms") or [])
    active_env: dict[str, str] = os.environ if env is None else env

    checks: list[dict[str, Any]] = []
    platform_name = _normalize_platform()
    if supported_platforms and platform_name not in supported_platforms:
        checks.append(
            check(
                "platform",
                "fail",
                f"Platform {platform_name!r} is not in supported_platforms {supported_platforms}",
                required=True,
                evidence={"platform": platform_name, "supported_platforms": supported_platforms},
            )
        )
    else:
        checks.append(
            check(
                "platform",
                "pass",
                f"Platform {platform_name!r} is supported",
                required=True,
                evidence={"platform": platform_name, "supported_platforms": supported_platforms},
            )
        )

    if runnable_mode == "reference_only":
        checks.append(
            check(
                "example.runnable_mode",
                "fail",
                "Code/script reference example without a standalone recipe; follow its README.md manually.",
                required=True,
                kind="configuration",
                evidence={"runnable_mode": "reference_only"},
            )
        )

    explicit_images: set[str] = set()
    for probe in effective.get("preflight_probes") or []:
        if not isinstance(probe, dict):
            continue
        if probe.get("kind") == "docker_image":
            arch_images = probe.get("arch_images")
            if isinstance(arch_images, dict) and arch_images:
                image_ref = str(arch_images.get(_normalize_arch()) or "").strip()
            else:
                image_ref = str(probe.get("image") or "").strip()
            if image_ref:
                explicit_images.add(image_ref)
        # Only binary availability is shared across entries in one catalog refresh.
        cacheable = binary_cache is not None and probe.get("kind") == "binary"
        key = (
            tier,
            str(probe.get("name")),
            bool(probe.get("optional")),
            str(probe.get("min_version") or ""),
        )
        if cacheable and key in binary_cache:
            checks.append(binary_cache[key])
            continue
        result = _evaluate_probe(
            probe,
            base=base,
            readiness_tier=tier,
            active_env=active_env,
            example_path=example_path,
        )
        if cacheable:
            binary_cache[key] = result
        checks.append(result)

    runtime_image = effective.get("runtime_image")
    if isinstance(runtime_image, str):
        runtime_image = runtime_image.strip()
        if runtime_image and runtime_image not in explicit_images:
            checks.append(
                _evaluate_probe(
                    {"kind": "docker_image", "image": runtime_image},
                    base=base,
                    readiness_tier=tier,
                    active_env=active_env,
                    example_path=example_path,
                )
            )

    recipe_rel = effective.get("recipe")
    if isinstance(recipe_rel, str) and recipe_rel and (base / "examples").is_dir():
        recipe_exists = (base / recipe_rel).is_file()
        checks.append(
            check(
                "example.recipe",
                "pass" if recipe_exists else "fail",
                f"Recipe exists: {recipe_rel}" if recipe_exists else f"Recipe missing: {recipe_rel}",
                required=True,
                kind="configuration",
                evidence={"recipe": recipe_rel},
            )
        )

    dockerfile_rel = effective.get("dockerfile")
    if isinstance(dockerfile_rel, str) and dockerfile_rel and (base / "examples").is_dir():
        dockerfile_exists = (base / dockerfile_rel).is_file()
        checks.append(
            check(
                "example.dockerfile",
                "pass" if dockerfile_exists else "fail",
                f"Dockerfile exists: {dockerfile_rel}"
                if dockerfile_exists
                else f"Dockerfile missing: {dockerfile_rel}",
                required=True,
                kind="configuration",
                evidence={"dockerfile": dockerfile_rel},
            )
        )

    has_failure = failed(checks)
    return {
        "schema_version": 1,
        "operation": "preflight_example",
        "example_id": example_id,
        "readiness_tier": tier,
        "execution_mode": selected_mode,
        "default_execution_mode": default_mode,
        "available_execution_modes": available_modes,
        "runnable_mode": runnable_mode,
        "runnable": not has_failure,
        "checks": checks,
        "notices": notices,
        "missing_setup_hint": None if not has_failure else effective.get("setup_command"),
    }
