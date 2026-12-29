#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Audit single version source, dual-mode dependency profiles, and container pin deduplication."""

from __future__ import annotations

import argparse
import ast
import json
import logging
import re
import sys
from pathlib import Path

from packaging.requirements import InvalidRequirement, Requirement
from tomllib import loads as load_toml

ROOT = Path(__file__).resolve().parents[1]
HARDCODED_PIN_RE = re.compile(r"\b(openjiuwen|openai)==[0-9A-Za-z._+-]+")
logger = logging.getLogger(__name__)


def read_init_version(init_path: Path) -> str:
    """Extract literal ``__version__`` from ``corsi/__init__.py`` without importing it."""
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        is_version_assign = any(isinstance(t, ast.Name) and t.id == "__version__" for t in node.targets)
        if is_version_assign and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            return node.value.value
    raise ValueError(f"Missing literal __version__ in {init_path}")


def _scan_dockerfiles_for_pins(root: Path) -> list[str]:
    issues: list[str] = []
    scan_dirs = [root / "containers", root / "examples"]
    for base in scan_dirs:
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*Dockerfile*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
                stripped = line.strip()
                if stripped.startswith("#"):
                    continue
                match = HARDCODED_PIN_RE.search(line)
                if match:
                    issues.append(f"{rel}:{lineno} duplicates hardcoded pin {match.group(0)!r}")
    return issues


def _audit_packaged_runtime_assets(root: Path, pyproject: dict) -> list[str]:
    issues: list[str] = []
    wheel_cfg = (((pyproject.get("tool") or {}).get("hatch") or {}).get("build") or {}).get("targets") or {}
    force_include = (wheel_cfg.get("wheel") or {}).get("force-include") or {}
    assets = ("pyproject.toml", "uv.lock", "README.md", "LICENSE", "Third_Party_Open_Source_Software_Notice.txt")
    for filename in assets:
        if not (root / filename).is_file():
            issues.append(f"Missing root container runtime asset: {filename}")
    for src, dst in force_include.items():
        if not isinstance(dst, str):
            continue
        normalized_dst = dst.replace("\\", "/")
        if "corsi/substrate/container" in normalized_dst or normalized_dst.startswith("containers/"):
            issues.append(f"Forbidden Hatch wheel force-include mapping for {src} -> {dst}")
    corsi_dir = root / "corsi"
    if corsi_dir.is_dir():
        for path in sorted(corsi_dir.rglob("*Dockerfile*")):
            if path.is_file() and "__pycache__" not in path.parts:
                rel = path.relative_to(root).as_posix()
                issues.append(f"Dockerfile must not exist inside corsi/ package: {rel}")
    return issues


def _audit_version_source(root: Path, pyproject: dict, effective_mode: str, issues: list[str]) -> str:
    project = pyproject.get("project") or {}
    dynamic = project.get("dynamic") or []
    version_cfg = ((pyproject.get("tool") or {}).get("hatch") or {}).get("version") or {}
    if "version" not in dynamic or version_cfg.get("path") != "corsi/__init__.py":
        issues.append("pyproject.toml must derive dynamic version from corsi/__init__.py")
    init_file = root / "corsi" / "__init__.py"
    try:
        version_str = read_init_version(init_file)
    except (OSError, ValueError) as exc:
        issues.append(str(exc))
        return ""
    if effective_mode == "release" and ".dev" in version_str:
        issues.append(f"Release mode forbids development version {version_str!r}")
    if effective_mode == "develop" and ".dev" not in version_str:
        issues.append(f"Develop mode requires a '.dev' development version, got {version_str!r}")
    return version_str


def _audit_dependencies(pyproject: dict, effective_mode: str, issues: list[str]) -> tuple[str, list[str]]:
    project = pyproject.get("project") or {}
    deps = list(project.get("dependencies") or [])
    dep_cfg = ((pyproject.get("tool") or {}).get("corsi") or {}).get("dependencies") or {}
    declared_mode = dep_cfg.get("mode", "")
    if declared_mode not in {"develop", "release"}:
        issues.append("pyproject.toml [tool.corsi.dependencies].mode must be 'develop' or 'release'")
    for profile_name in ("develop", "release"):
        if not isinstance(dep_cfg.get(profile_name), dict):
            issues.append(f"pyproject.toml [tool.corsi.dependencies.{profile_name}] must be declared")
    for raw in deps:
        try:
            req = Requirement(raw)
        except InvalidRequirement as exc:
            issues.append(f"Invalid PEP 508 requirement {raw!r}: {exc}")
            continue
        if effective_mode == "release" and req.url:
            issues.append(f"Release mode forbids direct URL dependency: {raw!r}")
    return declared_mode, deps


def audit_dependencies(root: Path = ROOT, mode: str | None = None) -> dict:
    """Audit single version source, dual-mode dependency settings, and container pins."""
    pyproject_path = root / "pyproject.toml"
    pyproject = load_toml(pyproject_path.read_text(encoding="utf-8"))
    dep_cfg = ((pyproject.get("tool") or {}).get("corsi") or {}).get("dependencies") or {}
    declared_mode = dep_cfg.get("mode") or "develop"
    effective_mode = mode or declared_mode
    issues: list[str] = []
    if effective_mode not in {"develop", "release"}:
        issues.append(f"Unsupported dependency mode: {effective_mode!r}")
    version_str = _audit_version_source(root, pyproject, effective_mode, issues)
    declared_mode, deps = _audit_dependencies(pyproject, effective_mode, issues)
    if mode is not None and declared_mode in {"develop", "release"} and declared_mode != effective_mode:
        issues.append(
            f"pyproject.toml [tool.corsi.dependencies].mode is {declared_mode!r}, expected {effective_mode!r}"
        )
    issues.extend(_scan_dockerfiles_for_pins(root))
    issues.extend(_audit_packaged_runtime_assets(root, pyproject))
    return {
        "ok": not issues,
        "mode": effective_mode,
        "declared_mode": declared_mode,
        "version": version_str,
        "dependencies": deps,
        "issues": issues,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Audit CO-RSI dual-mode dependency and version configuration.")
    parser.add_argument("--root", type=Path, default=ROOT, help="Repository root directory.")
    parser.add_argument("--check", action="store_true", help="Exit non-zero if any audit issue is found.")
    parser.add_argument("--mode", choices=("develop", "release"), default=None, help="Target mode to validate against.")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for dual-mode dependency and version checks."""
    logging.basicConfig(stream=sys.stdout, level=logging.INFO, format="%(message)s")
    args = _parse_args(argv)
    report = audit_dependencies(args.root.resolve(), mode=args.mode)
    if args.format == "json":
        logger.info("%s", json.dumps(report, ensure_ascii=False))
    else:
        status = "OK" if report["ok"] else "FAIL"
        logger.info(
            "dependency_mode=%s (declared=%s) version=%s status=%s",
            report["mode"],
            report["declared_mode"],
            report["version"],
            status,
        )
        for issue in report["issues"]:
            logger.info("ISSUE: %s", issue)
    if args.check and not report["ok"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
