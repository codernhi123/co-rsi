# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Check the framework and the selected Harness environment."""

import importlib.metadata
import os
import re
import sys

import tomllib

from corsi.harness.assets import asset


def _normalize_dist_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _openjiuwen_requirement(dependencies):
    from packaging.requirements import Requirement

    for raw in dependencies:
        req = Requirement(raw)
        if _normalize_dist_name(req.name) == "openjiuwen":
            return req
    raise ValueError("Project declaration is missing openjiuwen dependency")


def _load_project_metadata() -> dict:
    try:
        return tomllib.loads(asset("framework-project").read_text(encoding="utf-8"))["project"]
    except FileNotFoundError:
        meta = importlib.metadata.metadata("corsi")
        requires_python = meta.get("Requires-Python") or ">=3.11,<3.14"
        all_reqs = list(meta.get_all("Requires-Dist") or ())
        core_deps = [raw for raw in all_reqs if "; extra ==" not in raw]
        opt_deps = [raw.split(";", 1)[0].strip() for raw in all_reqs if "openjiuwen" in raw and "; extra ==" in raw]
        return {
            "requires-python": requires_python,
            "dependencies": core_deps,
            "optional-dependencies": {"openjiuwen": opt_deps},
        }


def check(backend="liteagent", *, environment=None, cancelled=lambda: False):
    from corsi.harness.registry import harness, resolve
    from corsi.substrate.diagnostics import host_checks

    selected = harness(backend)
    project = _load_project_metadata()
    all_deps = list(project.get("dependencies", ())) + list(
        project.get("optional-dependencies", {}).get("openjiuwen", ())
    )
    requires_openjiuwen = backend.startswith("jiuwenswarm")
    try:
        from packaging.specifiers import SpecifierSet
        from packaging.version import InvalidVersion, Version
    except ImportError:
        SpecifierSet = None
        InvalidVersion = ValueError
        Version = None
        requirement = next((v for v in all_deps if v.startswith("openjiuwen")), "")
        expected = requirement.removeprefix("openjiuwen").strip() or "*"
    else:
        req = _openjiuwen_requirement(all_deps)
        expected = str(req.specifier) or "*"
    try:
        actual = importlib.metadata.version("openjiuwen")
    except importlib.metadata.PackageNotFoundError:
        actual = None
    issues = [item["reason"] for item in host_checks() if item["status"] == "fail"]
    if SpecifierSet is None or Version is None:
        issues.append("Framework dependency metadata tools are missing")
    else:
        if sys.version.split()[0] not in SpecifierSet(project["requires-python"]):
            issues.append("Framework Python version is outside the supported range")
        if requires_openjiuwen:
            try:
                compatible = actual is not None and Version(actual) in req.specifier
            except InvalidVersion:
                compatible = False
            if not compatible:
                issues.append("Framework openjiuwen differs from the project declaration")
    result = dict(
        backend=backend,
        python=sys.version.split()[0],
        platform=sys.platform,
        requires_python=project["requires-python"],
        framework_openjiuwen=dict(expected=expected, installed=actual),
        model_configured={
            name: bool(os.environ.get(name)) for name in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "MODEL_NAME")
        },
        model_calls=0,
    )
    if selected.external:
        if environment is None:
            issues.append(f"{backend} requires a managed --environment")
        else:
            try:
                result["environment"] = resolve(selected.environment_check)(environment, cancelled=cancelled)
            except (ValueError, RuntimeError, OSError) as exc:
                issues.append(str(exc))
    elif selected.source_environment_check:
        if environment is None:
            issues.append(f"{backend} requires a prepared source --environment")
        else:
            try:
                result["source_environment"] = resolve(selected.source_environment_check)(environment)
            except (ValueError, RuntimeError, OSError) as exc:
                issues.append(str(exc))
    else:
        if selected.resource_check:
            issues.extend(resolve(selected.resource_check)())
        if environment is not None:
            issues.append("Bundled harness uses the main environment, not an external backend environment")
    return dict(result, ready=not issues, issues=issues)
