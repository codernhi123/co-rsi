#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Thin Stage 2 (L6) real-smoke helper for the corsi-release skill.

Consumes an already-built candidate Wheel (or installed venv Python) and
example source directory to probe host readiness and run selected real-world smoke
scenarios in parallel. Contains zero packaging or build logic.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_DIST_DIR = "dist"
DEFAULT_OCI_IMAGE = "corsi-liteagent:latest"
DEFAULT_WORKERS = 4
DEFAULT_TIMEOUT = 420
MIN_NODE_VERSION = (22, 13)
MIN_SECRET_SCAN_LEN = 8
SCENARIO_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("agent", "Agent 基线与演进"),
    ("workspace", "通用代码工程与 SDK"),
    ("coevolution", "复合协同演进"),
    ("game", "博弈与多智能体"),
    ("runtime", "多 Harness 与容器隔离"),
)
CATEGORY_NAMES: frozenset[str] = frozenset(name for name, _ in SCENARIO_CATEGORIES)
SENTINEL_ENV_NAME = "CORSI_SMOKE_SENTINEL_SECRET"
_NODE_VERSION_RE = re.compile(r"v?(\d+)\.(\d+)")
_CUSTOM_ID_CLEAN_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_GA_PRESETS = frozenset({"gepa", "ace", "ahe", "opro", "rrsi", "skillopt"})
_OCI_CANDIDATES = ("docker", "podman", "nerdctl")
_AGENT_ENV_ALIASES = {
    "api_key": ("OPENAI_API_KEY", "CORSI_MODEL_API_KEY"),
    "api_base": ("OPENAI_BASE_URL", "CORSI_MODEL_BASE_URL"),
    "model": ("MODEL_NAME", "CORSI_MODEL_NAME"),
    "worker_model": ("WORKER_MODEL_NAME", "MODEL_NAME", "CORSI_MODEL_NAME"),
}
_QA_LOCAL_ROWS = {
    "train": (
        {
            "id": "qa-train-1",
            "question": "Which city served as the imperial capital of Japan prior to 1868?",
            "answer": "Kyoto",
            "context": {
                "title": ["History of Kyoto"],
                "sentences": [["Kyoto served as the imperial capital of Japan before 1868."]],
            },
        },
        {
            "id": "qa-train-2",
            "question": "What element forms the hexagonal lattice of graphene?",
            "answer": "carbon",
            "context": {
                "title": ["Graphene"],
                "sentences": [["Graphene is a single planar layer of carbon atoms in a hexagonal lattice."]],
            },
        },
    ),
    "val": (
        {
            "id": "qa-val-1",
            "question": "Who created the Python programming language?",
            "answer": "Guido van Rossum",
            "context": {
                "title": ["Python"],
                "sentences": [["Guido van Rossum began implementing Python in December 1989."]],
            },
        },
        {
            "id": "qa-val-2",
            "question": "Which planet orbits the Sun while rotating clockwise?",
            "answer": "Venus",
            "context": {
                "title": ["Venus"],
                "sentences": [["Venus rotates clockwise while most planets rotate counterclockwise."]],
            },
        },
    ),
    "test": (
        {
            "id": "qa-test-1",
            "question": "In which country is Mount Kilimanjaro located?",
            "answer": "Tanzania",
            "context": {
                "title": ["Mount Kilimanjaro"],
                "sentences": [["Mount Kilimanjaro in Tanzania is the highest free-standing mountain on Earth."]],
            },
        },
        {
            "id": "qa-test-2",
            "question": "What is the deepest freshwater lake in the world?",
            "answer": "Lake Baikal",
            "context": {
                "title": ["Lake Baikal"],
                "sentences": [["Lake Baikal in Siberia is the deepest freshwater lake in the world."]],
            },
        },
    ),
}


@dataclass(frozen=True)
class ScenarioSpec:
    """Metadata and default execution contract for a built-in smoke scenario."""

    scenario_id: str
    category: str
    default_rounds: int
    kind: str
    source: str
    requires_llm: bool
    summary: str
    default_preset: str | None = None
    requires_node: bool = False
    requires_linux_x86_64: bool = False
    requires_oci: bool = False
    requires_landlock: bool = False
    requires_examples: bool = False


SCENARIO_SPECS: tuple[ScenarioSpec, ...] = (
    ScenarioSpec(
        scenario_id="agent-init-gepa",
        category="agent",
        default_rounds=2,
        kind="agent",
        source="init:agent",
        requires_llm=True,
        default_preset="gepa",
        summary="corsi init agent scaffold, gepa evolution, resume, and conditional --from-run transfer.",
    ),
    ScenarioSpec(
        scenario_id="agent-hello",
        category="agent",
        default_rounds=0,
        kind="agent",
        source="example:hello_world",
        requires_llm=True,
        requires_examples=True,
        summary="hello_world connectivity, doctor, baseline evaluate, and report.",
    ),
    ScenarioSpec(
        scenario_id="agent-skillopt",
        category="agent",
        default_rounds=2,
        kind="agent",
        source="example:searchqa",
        requires_llm=True,
        requires_examples=True,
        default_preset="skillopt",
        summary="searchqa example fetch with skillopt evolving skills/** independently.",
    ),
    ScenarioSpec(
        scenario_id="agent-aime",
        category="agent",
        default_rounds=1,
        kind="agent",
        source="example:aime",
        requires_llm=True,
        requires_examples=True,
        default_preset="gepa",
        summary="aime smoke profile (4/2/4) mathematical reasoning evolution.",
    ),
    ScenarioSpec(
        scenario_id="agent-qa-local",
        category="agent",
        default_rounds=1,
        kind="agent",
        source="inline:qa_local",
        requires_llm=True,
        default_preset="gepa",
        summary="Built-in hotpotqa local JSONL adapter with EM/F1 grading.",
    ),
    ScenarioSpec(
        scenario_id="workspace-quickstart",
        category="workspace",
        default_rounds=2,
        kind="workspace",
        source="example:workspace_quickstart",
        requires_llm=True,
        requires_examples=True,
        summary="Pure-Python workspace evolution using built-in direct_llm_patch operator.",
    ),
    ScenarioSpec(
        scenario_id="workspace-custom-sdk",
        category="workspace",
        default_rounds=2,
        kind="workspace",
        source="init:custom",
        requires_llm=True,
        summary="corsi init --template custom exercising external orchestrator/operator SDK.",
    ),
    ScenarioSpec(
        scenario_id="workspace-coev",
        category="coevolution",
        default_rounds=2,
        kind="workspace",
        source="example:artifact_harness_coevolution",
        requires_llm=True,
        requires_examples=True,
        summary="Composite Artifact x Harness co-evolution with dual-domain isolation and handoff.",
    ),
    ScenarioSpec(
        scenario_id="game-tank-baseline",
        category="game",
        default_rounds=0,
        kind="game_baseline",
        source="example:tank_arena",
        requires_llm=False,
        requires_node=True,
        requires_examples=True,
        summary="Offline tank_arena baseline evaluation and game_showcase verification.",
    ),
    ScenarioSpec(
        scenario_id="game-group-evolve",
        category="game",
        default_rounds=1,
        kind="game_group",
        source="example:tank_arena",
        requires_llm=True,
        requires_linux_x86_64=True,
        requires_landlock=True,
        requires_oci=True,
        requires_examples=True,
        summary="Group evolution hook requiring Linux Landlock and corsi-runtime-base:local.",
    ),
    ScenarioSpec(
        scenario_id="agent-liteagent-oci",
        category="runtime",
        default_rounds=0,
        kind="agent",
        source="example:hello_world",
        requires_llm=True,
        requires_oci=True,
        requires_examples=True,
        summary="Optional OCI container runtime readiness and hello_world evaluation.",
    ),
    ScenarioSpec(
        scenario_id="agent-jiuwenswarm",
        category="runtime",
        default_rounds=0,
        kind="agent",
        source="example:hello_world",
        requires_llm=True,
        requires_linux_x86_64=True,
        requires_examples=True,
        summary="GA jiuwenswarm backend smoke on native Linux x86_64.",
    ),
)
SPEC_BY_ID: dict[str, ScenarioSpec] = {spec.scenario_id: spec for spec in SCENARIO_SPECS}


@dataclass(frozen=True)
class ModelCredentials:
    """Normalized model endpoint settings without printing raw secrets."""

    api_key: str
    api_base: str
    model: str
    worker_model: str
    source: str

    def redacted_summary(self) -> dict[str, Any]:
        """Return safe boolean/non-secret credential readiness metadata."""
        return {
            "source": self.source,
            "has_api_key": bool(self.api_key),
            "api_base": self.api_base or None,
            "model": self.model or None,
            "worker_model": self.worker_model or None,
        }


@dataclass(frozen=True)
class RunOptions:
    """Shared immutable execution options passed to scenario workers."""

    venv_python: Path
    venv_corsi: Path
    examples_dir: Path | None
    scratch_root: Path
    output_dir: Path
    credentials: ModelCredentials
    preset: str | None
    max_attempts: int | None
    timeout_s: int
    token_limit: int | None
    cost_limit: float | None
    dataset_cache: Path | None
    sentinel_secret: str | None


@dataclass(frozen=True)
class ScenarioResult:
    """Structured outcome emitted for each scenario in summary.json."""

    scenario_id: str
    category: str
    status: str
    reason: str
    duration_s: float = 0.0
    baseline_score: float | None = None
    final_score: float | None = None
    version_count: int = 0
    attempt_count: int = 0
    run_dir: str | None = None
    log_path: str | None = None
    usage: dict[str, Any] | None = None
    extra: dict[str, Any] | None = None


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line.removeprefix("export ").strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _first_nonempty(mapping: dict[str, str], names: tuple[str, ...]) -> str:
    for name in names:
        val = (mapping.get(name) or "").strip()
        if val:
            return val
    return ""


def load_credentials(
    env_file: Path | None = None,
    environ: dict[str, str] | None = None,
) -> ModelCredentials:
    """Load credentials from optional env_file overlaid with process environ."""
    merged: dict[str, str] = {}
    sources: list[str] = []
    if env_file is not None and env_file.is_file():
        merged.update(_parse_env_file(env_file))
        sources.append(f"env_file:{env_file.name}")
    env_map = dict(os.environ if environ is None else environ)
    for key, val in env_map.items():
        if val:
            merged[key] = val
    if env_map:
        sources.append("environ")

    api_key = _first_nonempty(merged, _AGENT_ENV_ALIASES.get("api_key", ()))
    api_base = _first_nonempty(merged, _AGENT_ENV_ALIASES.get("api_base", ()))
    model = _first_nonempty(merged, _AGENT_ENV_ALIASES.get("model", ()))
    worker_model = _first_nonempty(merged, _AGENT_ENV_ALIASES.get("worker_model", ())) or model
    source = "+".join(sources) if sources else "none"
    return ModelCredentials(
        api_key=api_key,
        api_base=api_base,
        model=model,
        worker_model=worker_model,
        source=source,
    )


def _detect_node_version() -> tuple[str | None, bool]:
    node_bin = shutil.which("node")
    if node_bin is None:
        return None, False
    try:
        done = subprocess.run([node_bin, "--version"], capture_output=True, text=True, timeout=5, check=False)
    except OSError:
        return None, False
    raw = (done.stdout or "").strip()
    match = _NODE_VERSION_RE.search(raw)
    if not match or done.returncode != 0:
        return raw or None, False
    major, minor = int(match.group(1)), int(match.group(2))
    return raw, (major, minor) >= MIN_NODE_VERSION


def _detect_oci_cli() -> str | None:
    for candidate in _OCI_CANDIDATES:
        if shutil.which(candidate) is not None:
            return candidate
    return None


def _detect_landlock() -> bool:
    if platform.system() != "Linux":
        return False
    lsm_path = Path("/sys/kernel/security/lsm")
    if lsm_path.is_file():
        return "landlock" in lsm_path.read_text(encoding="utf-8", errors="ignore").lower()
    release = platform.release().split(".", 2)
    if len(release) >= 2 and release[0].isdigit() and release[1].isdigit():
        return (int(release[0]), int(release[1])) >= (5, 13)
    return False


def _discover_wheel(dist_dir: Path, wheel_arg: Path | None) -> Path | None:
    if wheel_arg is not None:
        resolved = wheel_arg.expanduser().resolve()
        return resolved if resolved.is_file() else None
    if not dist_dir.is_dir():
        return None
    wheels = sorted(dist_dir.glob("*.whl"))
    return wheels[-1].resolve() if wheels else None


def _discover_examples_dir(dist_dir: Path, examples_arg: Path | None) -> Path | None:
    if examples_arg is not None:
        resolved = examples_arg.expanduser().resolve()
        return resolved if resolved.is_dir() else None
    candidate = dist_dir / "examples"
    if candidate.is_dir() and any(candidate.iterdir()):
        return candidate.resolve()
    repo_examples = Path(__file__).resolve().parents[4] / "examples"
    return repo_examples.resolve() if repo_examples.is_dir() else None


def _probe_host_capabilities() -> dict[str, Any]:
    node_version, node_ok = _detect_node_version()
    oci_cli = _detect_oci_cli()
    system = platform.system()
    machine = platform.machine().lower()
    is_linux_x86_64 = system == "Linux" and machine in ("x86_64", "amd64")
    has_landlock = _detect_landlock()
    return {
        "system": system,
        "machine": machine,
        "node_version": node_version,
        "node_ok": node_ok,
        "oci_cli": oci_cli,
        "is_linux_x86_64": is_linux_x86_64,
        "has_landlock": has_landlock,
    }


def host_capability_availability(
    spec: ScenarioSpec,
    *,
    node_ok: bool,
    is_linux_x86_64: bool,
    oci_cli: str | None,
    has_landlock: bool,
) -> tuple[bool, str]:
    missing: list[str] = []
    if spec.requires_node and not node_ok:
        missing.append("node >= 22.13")
    if spec.requires_linux_x86_64 and not is_linux_x86_64:
        missing.append("Linux x86_64 host")
    if spec.requires_oci and not oci_cli:
        missing.append("OCI CLI (docker/podman/nerdctl)")
    if spec.requires_landlock and not has_landlock:
        missing.append("Linux Landlock support")
    if missing:
        return False, "missing: " + ", ".join(missing)
    return True, "ready"


def _scenario_availability(
    spec: ScenarioSpec,
    *,
    has_wheel_or_python: bool,
    has_examples: bool,
    creds: ModelCredentials,
    node_ok: bool,
    is_linux_x86_64: bool,
    oci_cli: str | None,
    has_landlock: bool,
) -> tuple[bool, str]:
    missing: list[str] = []
    if not has_wheel_or_python:
        missing.append("candidate wheel or --python")
    if spec.requires_examples and not has_examples:
        missing.append("examples source dir")
    if spec.requires_llm and not (creds.api_key and creds.api_base and creds.model):
        missing.append("model credentials (API key/base URL/model)")
    host_ok, host_reason = host_capability_availability(
        spec,
        node_ok=node_ok,
        is_linux_x86_64=is_linux_x86_64,
        oci_cli=oci_cli,
        has_landlock=has_landlock,
    )
    if not host_ok:
        missing.append(host_reason.removeprefix("missing: "))
    if missing:
        return False, "missing: " + ", ".join(missing)
    return True, "ready"


def discover_catalog_summary(repo_root: Path | None = None) -> dict[str, Any]:
    """Read catalog.yaml dynamically and return grouped example counts without hardcoding totals."""
    base = Path(__file__).resolve().parents[4] if repo_root is None else repo_root
    catalog_path = base / "corsi" / "application" / "catalog" / "catalog.yaml"
    if not catalog_path.is_file():
        return {"available": False}
    data = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
    examples = data.get("examples") or {}
    by_maturity: dict[str, int] = {}
    by_target_kind: dict[str, int] = {}
    ga_examples: list[str] = []
    total_fetch = 0
    for name, meta in examples.items():
        if not isinstance(meta, dict) or meta.get("distribution") != "fetch":
            continue
        total_fetch += 1
        maturity = str(meta.get("maturity") or "unknown")
        target_kind = str(meta.get("target_kind") or "unknown")
        by_maturity[maturity] = by_maturity.get(maturity, 0) + 1
        by_target_kind[target_kind] = by_target_kind.get(target_kind, 0) + 1
        if maturity.upper() == "GA":
            ga_examples.append(name)
    return {
        "available": True,
        "total_fetch": total_fetch,
        "by_maturity": by_maturity,
        "by_target_kind": by_target_kind,
        "ga_examples": ga_examples,
    }


def _build_categories_summary(scenarios_payload: list[dict[str, Any]]) -> list[dict[str, Any]]:
    by_category: dict[str, list[dict[str, Any]]] = {}
    for item in scenarios_payload:
        by_category.setdefault(str(item.get("category") or ""), []).append(item)
    summary: list[dict[str, Any]] = []
    for cat_name, cat_title in SCENARIO_CATEGORIES:
        items = by_category.get(cat_name) or []
        available_rep: str | None = None
        available_count = 0
        for item in items:
            if item.get("available"):
                available_count += 1
                if available_rep is None:
                    available_rep = str(item["scenario_id"])
        summary.append(
            {
                "category": cat_name,
                "title": cat_title,
                "scenario_ids": [str(item["scenario_id"]) for item in items],
                "default_representative": str(items[0]["scenario_id"]) if items else None,
                "available_representative": available_rep,
                "available_count": available_count,
                "total_count": len(items),
            }
        )
    return summary


def probe_environment(
    *,
    dist_dir: Path,
    wheel: Path | None = None,
    examples_dir: Path | None = None,
    python_path: Path | None = None,
    env_file: Path | None = None,
    dataset_cache: Path | None = None,
) -> dict[str, Any]:
    """Collect read-only environment readiness facts without leaking secrets."""
    resolved_dist = dist_dir.expanduser().resolve()
    found_wheel = _discover_wheel(resolved_dist, wheel)
    found_examples = _discover_examples_dir(resolved_dist, examples_dir)
    found_python = python_path.expanduser().resolve() if python_path and python_path.is_file() else None
    creds = load_credentials(env_file=env_file)
    host_caps = _probe_host_capabilities()

    scenarios_payload: list[dict[str, Any]] = []
    for spec in SCENARIO_SPECS:
        available, reason = _scenario_availability(
            spec,
            has_wheel_or_python=bool(found_wheel or found_python),
            has_examples=bool(found_examples),
            creds=creds,
            node_ok=host_caps["node_ok"],
            is_linux_x86_64=host_caps["is_linux_x86_64"],
            oci_cli=host_caps["oci_cli"],
            has_landlock=host_caps["has_landlock"],
        )
        scenarios_payload.append(
            {
                **asdict(spec),
                "available": available,
                "reason": reason,
            }
        )

    return {
        "host": {
            "os": host_caps["system"],
            "arch": host_caps["machine"],
            "python": platform.python_version(),
            "uv": shutil.which("uv"),
            "node": host_caps["node_version"],
            "node_ge_22_13": host_caps["node_ok"],
            "oci_cli": host_caps["oci_cli"],
            "linux_x86_64": host_caps["is_linux_x86_64"],
            "landlock": host_caps["has_landlock"],
        },
        "artifacts": {
            "dist_dir": str(resolved_dist),
            "wheel": str(found_wheel) if found_wheel else None,
            "examples_dir": str(found_examples) if found_examples else None,
            "python": str(found_python) if found_python else None,
            "dataset_cache": str(dataset_cache.expanduser().resolve()) if dataset_cache else None,
        },
        "credentials": creds.redacted_summary(),
        "catalog_summary": discover_catalog_summary(),
        "categories": _build_categories_summary(scenarios_payload),
        "scenarios": scenarios_payload,
    }


def _category_candidates(cat_name: str) -> list[str]:
    if cat_name not in CATEGORY_NAMES:
        known = ", ".join(sorted(CATEGORY_NAMES))
        raise ValueError(f"Unknown category {cat_name!r} (known: {known})")
    return [spec.scenario_id for spec in SCENARIO_SPECS if spec.category == cat_name]


def _by_category_representatives() -> list[str]:
    reps: list[str] = []
    for cat_name, _ in SCENARIO_CATEGORIES:
        first = next((spec.scenario_id for spec in SCENARIO_SPECS if spec.category == cat_name), None)
        if first is not None:
            reps.append(first)
    return reps


def expand_scenarios(raw: str) -> list[str]:
    """Expand category aliases ('by-category', 'category:<name>', 'all') and explicit scenario IDs."""
    tokens = [item.strip() for item in raw.split(",") if item.strip()]
    if not tokens:
        raise ValueError(
            "No scenarios selected; pass 'by-category', 'category:<name>', 'all', or scenario IDs."
        )
    expanded: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if token == "all":
            candidates = [spec.scenario_id for spec in SCENARIO_SPECS]
        elif token == "by-category":
            candidates = _by_category_representatives()
        elif token.startswith("category:"):
            candidates = _category_candidates(token.removeprefix("category:").strip())
        elif token in SPEC_BY_ID:
            candidates = [token]
        else:
            known = ", ".join(spec.scenario_id for spec in SCENARIO_SPECS)
            raise ValueError(f"Unknown scenario or category {token!r} (known: {known})")
        for scenario_id in candidates:
            if scenario_id not in seen:
                seen.add(scenario_id)
                expanded.append(scenario_id)
    return expanded


def resolve_scenarios_for_host(
    raw: str,
    host_availability: dict[str, tuple[bool, str]],
) -> tuple[list[str], dict[str, str]]:
    """Expand scenario tokens; adapt 'by-category' to host capabilities without dropping explicit picks."""
    tokens = [item.strip() for item in raw.split(",") if item.strip()]
    if not tokens:
        raise ValueError(
            "No scenarios selected; pass 'by-category', 'category:<name>', 'all', or scenario IDs."
        )
    selected: list[str] = []
    seen: set[str] = set()
    skip_reasons: dict[str, str] = {}
    for token in tokens:
        if token == "by-category":
            for cat_name, _ in SCENARIO_CATEGORIES:
                cat_specs = [spec for spec in SCENARIO_SPECS if spec.category == cat_name]
                chosen: str | None = None
                for spec in cat_specs:
                    ok, _ = host_availability.get(spec.scenario_id, (False, "unknown"))
                    if ok:
                        chosen = spec.scenario_id
                        break
                if chosen is not None:
                    if chosen not in seen:
                        seen.add(chosen)
                        selected.append(chosen)
                else:
                    for spec in cat_specs:
                        _, reason = host_availability.get(spec.scenario_id, (False, "unavailable"))
                        skip_reasons[spec.scenario_id] = f"host unavailable ({reason})"
        elif token == "all":
            candidates = [spec.scenario_id for spec in SCENARIO_SPECS]
            for scenario_id in candidates:
                if scenario_id not in seen:
                    seen.add(scenario_id)
                    selected.append(scenario_id)
        elif token.startswith("category:"):
            for scenario_id in _category_candidates(token.removeprefix("category:").strip()):
                if scenario_id not in seen:
                    seen.add(scenario_id)
                    selected.append(scenario_id)
        elif token in SPEC_BY_ID:
            if token not in seen:
                seen.add(token)
                selected.append(token)
        else:
            known = ", ".join(spec.scenario_id for spec in SCENARIO_SPECS)
            raise ValueError(f"Unknown scenario or category {token!r} (known: {known})")
    for scenario_id in selected:
        skip_reasons.pop(scenario_id, None)
    return selected, skip_reasons


def build_clean_env(
    creds: ModelCredentials,
    *,
    base_env: dict[str, str] | None = None,
    xdg_root: Path | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Return a clean subprocess environment without PYTHONPATH."""
    env = dict(os.environ if base_env is None else base_env)
    env.pop("PYTHONPATH", None)
    env["PYTHONNOUSERSITE"] = "1"
    if xdg_root is not None:
        config_home = xdg_root / "config"
        cache_home = xdg_root / "cache"
        data_home = xdg_root / "data"
        config_home.mkdir(parents=True, exist_ok=True)
        cache_home.mkdir(parents=True, exist_ok=True)
        data_home.mkdir(parents=True, exist_ok=True)
        env["XDG_CONFIG_HOME"] = str(config_home)
        env["XDG_CACHE_HOME"] = str(cache_home)
        env["XDG_DATA_HOME"] = str(data_home)
    if creds.api_key:
        env["OPENAI_API_KEY"] = creds.api_key
        env["CORSI_MODEL_API_KEY"] = creds.api_key
    if creds.api_base:
        env["OPENAI_BASE_URL"] = creds.api_base
        env["CORSI_MODEL_BASE_URL"] = creds.api_base
    if creds.model:
        env["MODEL_NAME"] = creds.model
        env["CORSI_MODEL_NAME"] = creds.model
    if creds.worker_model:
        env["WORKER_MODEL_NAME"] = creds.worker_model
    if extra:
        env.update(extra)
    return env


def _write_agent_dotenv(workspace_dir: Path, creds: ModelCredentials) -> Path:
    dotenv_path = workspace_dir / ".env"
    lines = [
        f"OPENAI_API_KEY={creds.api_key}",
        f"OPENAI_BASE_URL={creds.api_base}",
        f"MODEL_NAME={creds.model}",
        f"WORKER_MODEL_NAME={creds.worker_model or creds.model}",
    ]
    dotenv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dotenv_path


def _apply_budget_overrides(
    loop_cfg: dict[str, Any],
    *,
    token_limit: int | None,
    cost_limit: float | None,
) -> None:
    if token_limit is None and cost_limit is None:
        return
    budget = dict(loop_cfg.get("budget") or {}) if isinstance(loop_cfg.get("budget"), dict) else {}
    if token_limit is not None:
        budget["token_limit"] = token_limit
    if cost_limit is not None:
        budget["cost_limit"] = cost_limit
    loop_cfg["budget"] = budget


def _inject_workspace_model_config(doc: dict[str, Any], creds: ModelCredentials) -> None:
    """Inject model endpoint and env var name without embedding any raw API key."""
    worker = dict(doc.get("worker") or {}) if isinstance(doc.get("worker"), dict) else {}
    client = dict(worker.get("client") or {}) if isinstance(worker.get("client"), dict) else {}
    config = dict(client.get("config") or {}) if isinstance(client.get("config"), dict) else {}
    model_name = creds.worker_model or creds.model
    if model_name:
        config["model"] = model_name
        worker["model_name"] = model_name
    if creds.api_base:
        config["api_base"] = creds.api_base
    config["api_key_env"] = "CORSI_MODEL_API_KEY"
    client.setdefault("module", "corsi.substrate.metering.model_client")
    client.setdefault("name", "AgentCoreClient")
    client["config"] = config
    worker["client"] = client
    worker.setdefault("provider", "custom")
    doc["worker"] = worker


def patch_workspace_recipe(
    recipe_path: Path,
    creds: ModelCredentials,
    *,
    max_attempts: int | None = None,
    outer_rounds: int | None = None,
    token_limit: int | None = None,
    cost_limit: float | None = None,
) -> dict[str, Any]:
    """Patch a workspace recipe YAML in place with model endpoint and loop overrides."""
    doc = yaml.safe_load(recipe_path.read_text(encoding="utf-8")) or {}
    _inject_workspace_model_config(doc, creds)
    loop_cfg = dict(doc.get("loop") or {}) if isinstance(doc.get("loop"), dict) else {}
    if outer_rounds is not None:
        orchestrator = dict(doc.get("orchestrator") or {}) if isinstance(doc.get("orchestrator"), dict) else {}
        orch_cfg = dict(orchestrator.get("config") or {}) if isinstance(orchestrator.get("config"), dict) else {}
        orch_cfg["outer_rounds"] = outer_rounds
        orchestrator["config"] = orch_cfg
        doc["orchestrator"] = orchestrator
        loop_cfg["max_attempts"] = max_attempts if max_attempts is not None else outer_rounds * 2
    elif max_attempts is not None:
        loop_cfg["max_attempts"] = max_attempts
    _apply_budget_overrides(loop_cfg, token_limit=token_limit, cost_limit=cost_limit)
    doc["loop"] = loop_cfg
    recipe_path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return doc


def patch_agent_recipe(
    recipe_path: Path,
    *,
    preset: str | None = None,
    backend: str | None = None,
    max_attempts: int | None = None,
    benchmark_profile: str | None = None,
    token_limit: int | None = None,
    cost_limit: float | None = None,
) -> dict[str, Any]:
    """Patch an agent recipe YAML in place with preset, backend, profile, and loop overrides."""
    doc = yaml.safe_load(recipe_path.read_text(encoding="utf-8")) or {}
    if backend is not None:
        target = dict(doc.get("target") or {}) if isinstance(doc.get("target"), dict) else {}
        target["backend"] = backend
        doc["target"] = target
    if preset is not None:
        if preset not in _GA_PRESETS:
            allowed = ", ".join(sorted(_GA_PRESETS))
            raise ValueError(f"Unsupported preset {preset!r}; expected one of: {allowed}")
        doc["orchestrator"] = {"preset": preset}
    if benchmark_profile is not None:
        evaluation = dict(doc.get("evaluation") or {}) if isinstance(doc.get("evaluation"), dict) else {}
        benchmark = dict(evaluation.get("benchmark") or {}) if isinstance(evaluation.get("benchmark"), dict) else {}
        benchmark["profile"] = benchmark_profile
        evaluation["benchmark"] = benchmark
        doc["evaluation"] = evaluation
    loop_cfg = dict(doc.get("loop") or {}) if isinstance(doc.get("loop"), dict) else {}
    if max_attempts is not None:
        loop_cfg["max_attempts"] = max_attempts
    _apply_budget_overrides(loop_cfg, token_limit=token_limit, cost_limit=cost_limit)
    if loop_cfg:
        doc["loop"] = loop_cfg
    recipe_path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return doc


def patch_tank_baseline_recipe(recipe_path: Path, installed_corsi_dir: Path) -> dict[str, Any]:
    """Rewrite tank_arena/baseline.yaml relative target.context to the installed package."""
    doc = yaml.safe_load(recipe_path.read_text(encoding="utf-8")) or {}
    target = dict(doc.get("target") or {}) if isinstance(doc.get("target"), dict) else {}
    context_dir = installed_corsi_dir / "adapters" / "benchmark" / "games" / "tank" / "context"
    target["context"] = str(context_dir.resolve())
    doc["target"] = target
    recipe_path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return doc


def write_qa_local_fixture(workspace_dir: Path, *, preset: str, max_attempts: int) -> Path:
    data_dir = workspace_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    for split, rows in _QA_LOCAL_ROWS.items():
        content = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
        (data_dir / f"{split}.jsonl").write_text(content, encoding="utf-8")
    recipe = {
        "name": "smoke-qa-local",
        "target": {"kind": "agent", "backend": "liteagent"},
        "orchestrator": {"preset": preset},
        "loop": {"max_attempts": max_attempts},
        "evaluation": {
            "benchmark": {
                "use": "hotpotqa",
                "config": {
                    "source": "local",
                    "seed": 0,
                    "splits": {
                        "train": "data/train.jsonl",
                        "val": "data/val.jsonl",
                        "test": "data/test.jsonl",
                    },
                },
            }
        },
    }
    recipe_path = workspace_dir / "recipe.yaml"
    recipe_path.write_text(yaml.safe_dump(recipe, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return recipe_path


def _primary_metric_value(evaluation: dict[str, Any], primary_metric: str | None) -> float | None:
    metrics = evaluation.get("metrics")
    if not isinstance(metrics, dict):
        return None
    if primary_metric and isinstance(metrics.get(primary_metric), (int, float)):
        return float(metrics.get(primary_metric))
    for key in ("score", "correct", "f1", "exact_match"):
        val = metrics.get(key)
        if isinstance(val, (int, float)):
            return float(val)
    return None


def _extract_scores_from_report(report: dict[str, Any]) -> tuple[float | None, float | None]:
    benchmark = report.get("benchmark") if isinstance(report.get("benchmark"), dict) else {}
    primary_metric = benchmark.get("primary_metric") if isinstance(benchmark.get("primary_metric"), str) else None
    root_id = report.get("root_id")
    selected_id = report.get("selected_version")
    evaluations = report.get("evaluations") if isinstance(report.get("evaluations"), list) else []

    baseline_score: float | None = None
    final_score: float | None = None
    for item in evaluations:
        if not isinstance(item, dict):
            continue
        score = _primary_metric_value(item, primary_metric)
        if score is None:
            continue
        snap_id = item.get("snapshot_id")
        if root_id and snap_id == root_id and baseline_score is None:
            baseline_score = score
        if selected_id and snap_id == selected_id:
            final_score = score
        elif final_score is None:
            final_score = score
    if baseline_score is None and evaluations and isinstance(evaluations[0], dict):
        baseline_score = _primary_metric_value(evaluations[0], primary_metric)
    return baseline_score, final_score


def _extract_correctness(report: dict[str, Any], snapshot_id: Any) -> float | None:
    evaluations = report.get("evaluations") if isinstance(report.get("evaluations"), list) else []
    for item in reversed(evaluations):
        if not isinstance(item, dict):
            continue
        if snapshot_id is not None and item.get("snapshot_id") != snapshot_id:
            continue
        metrics = item.get("metrics")
        if isinstance(metrics, dict) and isinstance(metrics.get("correctness"), (int, float)):
            return float(metrics.get("correctness"))
    return None


def _has_metering_or_evals(report: dict[str, Any]) -> bool:
    evaluations = report.get("evaluations") if isinstance(report.get("evaluations"), list) else []
    if evaluations:
        return True
    usage = report.get("usage") if isinstance(report.get("usage"), dict) else {}
    total_tokens = usage.get("total_tokens")
    return isinstance(total_tokens, (int, float)) and total_tokens > 0


def _evaluate_workspace_outcome(
    scenario_id: str,
    report: dict[str, Any],
    baseline: float | None,
    final: float | None,
    version_count: int,
) -> tuple[bool, str]:
    if scenario_id == "workspace-quickstart":
        if baseline is None or baseline >= 1.0:
            return False, f"expected baseline < 1.0, got {baseline!r}"
        if version_count <= 1:
            return False, f"expected evolved code diff (versions > 1), got {version_count}"
        if final is None or final < baseline:
            return False, f"score regressed: baseline={baseline}, final={final}"
        return True, f"baseline={baseline} -> final={final}, versions={version_count}"

    if scenario_id == "workspace-custom-sdk":
        if baseline is None or baseline >= 1.0:
            return False, f"expected baseline < 1.0, got {baseline!r}"
        if version_count <= 1:
            return False, f"expected evolved code diff (versions > 1), got {version_count}"
        if final is None or final < baseline:
            return False, f"score regressed: baseline={baseline}, final={final}"
        return True, f"baseline={baseline} -> final={final}, versions={version_count}"

    if scenario_id == "workspace-coev":
        if version_count <= 1:
            return False, f"expected co-evolution versions > 1, got {version_count}"
        root_corr = _extract_correctness(report, report.get("root_id"))
        final_corr = _extract_correctness(report, report.get("selected_version"))
        if root_corr is not None and final_corr is not None and final_corr < root_corr:
            return False, f"correctness regressed: {root_corr} -> {final_corr}"
        return True, f"baseline={baseline} -> final={final}, versions={version_count}"

    return True, f"baseline={baseline} -> final={final}, versions={version_count}"


def evaluate_scenario_outcome(
    scenario_id: str,
    report: dict[str, Any],
    *,
    checkpoint_ok: bool = True,
    resume_ok: bool = True,
) -> tuple[bool, str]:
    """Judge whether a committed scenario report meets its reasonable-result contract."""
    if not isinstance(report, dict):
        return False, "report payload is not a JSON object"
    if not checkpoint_ok:
        return False, "checkpoint list check failed"
    if not resume_ok:
        return False, "resume check failed"

    baseline, final = _extract_scores_from_report(report)
    versions = report.get("versions") if isinstance(report.get("versions"), list) else []
    version_count = len(versions)
    reason = str(report.get("reason") or "")

    if scenario_id == "agent-hello":
        if final != 1.0:
            return False, f"expected hello_world score 1.0, got {final!r}"
        return True, "score=1.0"

    if scenario_id == "agent-init-gepa":
        if not _has_metering_or_evals(report):
            return False, "no evaluations or metering recorded"
        if "perfect_minibatch" in reason:
            return True, f"short-circuited cleanly ({reason}), versions={version_count}"
        return True, f"baseline={baseline} -> final={final}, versions={version_count}"

    if scenario_id == "agent-skillopt":
        if not _has_metering_or_evals(report):
            return False, "no evaluations or metering recorded"
        return True, f"baseline={baseline} -> final={final}, versions={version_count}"

    if scenario_id.startswith("workspace-"):
        return _evaluate_workspace_outcome(scenario_id, report, baseline, final, version_count)

    if not _has_metering_or_evals(report):
        return False, "no evaluations recorded"
    return True, f"baseline={baseline} -> final={final}, versions={version_count}"


def scan_plaintext_secrets(roots: list[Path], secrets: list[str]) -> list[str]:
    """Scan UTF-8 files under roots for any plaintext secret occurrences."""
    needles = [value for value in secrets if value and len(value) >= MIN_SECRET_SCAN_LEN]
    if not needles:
        return []
    hits: list[str] = []
    for root in roots:
        if not root.exists():
            continue
        files = [root] if root.is_file() else [path for path in root.rglob("*") if path.is_file()]
        for path in files:
            try:
                content = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            for needle in needles:
                if needle in content:
                    hits.append(str(path))
                    break
    return hits


def _run_logged(
    cmd: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    log_handle: Any,
    deadline: float,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    remaining = max(1.0, deadline - time.monotonic())
    log_handle.write(f"\n$ {' '.join(cmd)}\n")
    log_handle.flush()
    done = subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=remaining,
        check=False,
    )
    if done.stdout:
        log_handle.write(done.stdout)
        if not done.stdout.endswith("\n"):
            log_handle.write("\n")
    if done.stderr:
        log_handle.write("[stderr]\n" + done.stderr)
        if not done.stderr.endswith("\n"):
            log_handle.write("\n")
    log_handle.flush()
    if check and done.returncode != 0:
        raise RuntimeError(f"command exited {done.returncode}: {' '.join(cmd[:4])}")
    return done


def _installed_corsi_dir(venv_python: Path, cwd: Path, env: dict[str, str]) -> Path:
    done = subprocess.run(
        [str(venv_python), "-c", "import corsi, pathlib; print(pathlib.Path(corsi.__file__).resolve().parent)"],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return Path(done.stdout.strip())


def _prepare_scenario_workspace(
    spec: ScenarioSpec,
    opts: RunOptions,
    workspace_dir: Path,
    env: dict[str, str],
    log_handle: Any,
    deadline: float,
) -> Path:
    corsi = str(opts.venv_corsi)
    preset = opts.preset or spec.default_preset or "gepa"
    rounds = opts.max_attempts if opts.max_attempts is not None else spec.default_rounds

    if spec.source.startswith("example:"):
        example_name = spec.source.split(":", 1)[1]
        if opts.examples_dir is None:
            raise RuntimeError(f"{spec.scenario_id} requires --examples-dir")
        _run_logged(
            [corsi, "example", "fetch", example_name, "--source", str(opts.examples_dir), "--dest", str(workspace_dir)],
            cwd=opts.scratch_root,
            env=env,
            log_handle=log_handle,
            deadline=deadline,
        )
        recipe_path = workspace_dir / ("baseline.yaml" if spec.kind == "game_baseline" else "recipe.yaml")
        if spec.scenario_id == "workspace-coev":
            recipe_path = workspace_dir / "coevolution.yaml"
    elif spec.source == "init:agent":
        _run_logged(
            [corsi, "init", "--dir", str(workspace_dir), "--template", "agent", "--preset", preset],
            cwd=opts.scratch_root,
            env=env,
            log_handle=log_handle,
            deadline=deadline,
        )
        recipe_path = workspace_dir / "recipe.yaml"
    elif spec.source == "init:custom":
        _run_logged(
            [corsi, "init", "--dir", str(workspace_dir), "--template", "custom"],
            cwd=opts.scratch_root,
            env=env,
            log_handle=log_handle,
            deadline=deadline,
        )
        recipe_path = workspace_dir / "recipe.yaml"
    elif spec.source == "inline:qa_local":
        recipe_path = write_qa_local_fixture(workspace_dir, preset=preset, max_attempts=rounds)
    else:
        raise RuntimeError(f"Unsupported scenario source: {spec.source}")

    if spec.kind == "workspace":
        outer = rounds if spec.scenario_id == "workspace-coev" else None
        patch_workspace_recipe(
            recipe_path,
            opts.credentials,
            max_attempts=None if outer is not None else rounds,
            outer_rounds=outer,
            token_limit=opts.token_limit,
            cost_limit=opts.cost_limit,
        )
    elif spec.kind == "agent":
        backend = "jiuwenswarm" if spec.scenario_id == "agent-jiuwenswarm" else None
        profile = "smoke" if spec.scenario_id == "agent-aime" else None
        patch_agent_recipe(
            recipe_path,
            preset=opts.preset if opts.preset else (spec.default_preset if spec.scenario_id != "agent-hello" else None),
            backend=backend,
            max_attempts=rounds,
            benchmark_profile=profile,
            token_limit=opts.token_limit,
            cost_limit=opts.cost_limit,
        )
        _write_agent_dotenv(workspace_dir, opts.credentials)
    elif spec.kind == "game_baseline":
        patch_tank_baseline_recipe(recipe_path, _installed_corsi_dir(opts.venv_python, workspace_dir, env))
    return recipe_path


def _read_report_and_checkpoint(
    opts: RunOptions,
    workspace_dir: Path,
    run_dir: Path,
    env: dict[str, str],
    log_handle: Any,
    deadline: float,
) -> tuple[dict[str, Any], bool]:
    corsi = str(opts.venv_corsi)
    rep_done = _run_logged(
        [corsi, "report", "--output", str(run_dir), "--format", "json"],
        cwd=workspace_dir,
        env=env,
        log_handle=log_handle,
        deadline=deadline,
    )
    report = json.loads(rep_done.stdout)
    ckpt_done = _run_logged(
        [corsi, "checkpoint", "list", "--source", str(run_dir), "--format", "json"],
        cwd=workspace_dir,
        env=env,
        log_handle=log_handle,
        deadline=deadline,
        check=False,
    )
    checkpoint_ok = ckpt_done.returncode == 0
    if checkpoint_ok:
        try:
            json.loads(ckpt_done.stdout)
        except json.JSONDecodeError:
            checkpoint_ok = False
    return report, checkpoint_ok


def _build_scenario_result(
    spec: ScenarioSpec,
    report: dict[str, Any],
    *,
    passed: bool,
    reason: str,
    duration_s: float,
    run_dir: Path,
    log_path: Path,
    extra: dict[str, Any] | None = None,
) -> ScenarioResult:
    baseline, final = _extract_scores_from_report(report)
    versions = report.get("versions") if isinstance(report.get("versions"), list) else []
    attempts = report.get("attempts") if isinstance(report.get("attempts"), list) else []
    usage = report.get("usage") if isinstance(report.get("usage"), dict) else None
    return ScenarioResult(
        scenario_id=spec.scenario_id,
        category=spec.category,
        status="PASS" if passed else "FAIL",
        reason=reason,
        duration_s=round(duration_s, 2),
        baseline_score=baseline,
        final_score=final,
        version_count=len(versions),
        attempt_count=len(attempts),
        run_dir=str(run_dir),
        log_path=str(log_path),
        usage=usage,
        extra=extra,
    )


def _execute_game_baseline(
    spec: ScenarioSpec,
    opts: RunOptions,
    workspace_dir: Path,
    recipe_path: Path,
    run_dir: Path,
    env: dict[str, str],
    log_handle: Any,
    deadline: float,
    start: float,
    log_path: Path,
) -> ScenarioResult:
    corsi = str(opts.venv_corsi)
    _run_logged(
        [corsi, "doctor", "--recipe", str(recipe_path), "--components"],
        cwd=workspace_dir,
        env=env,
        log_handle=log_handle,
        deadline=deadline,
    )
    prep_done = _run_logged(
        [corsi, "prepare", "--recipe", str(recipe_path), "--output", str(run_dir), "--format", "json"],
        cwd=workspace_dir,
        env=env,
        log_handle=log_handle,
        deadline=deadline,
    )
    root_id = str((json.loads(prep_done.stdout) or {}).get("root_id") or "")
    if not root_id:
        raise RuntimeError("tank_arena prepare did not return root_id")
    _run_logged(
        [
            corsi,
            "evaluate",
            "--output",
            str(run_dir),
            "--snapshot",
            root_id,
            "--split",
            "val",
            "--evaluation-id",
            "baseline-1",
        ],
        cwd=workspace_dir,
        env=env,
        log_handle=log_handle,
        deadline=deadline,
    )
    report, ckpt_ok = _read_report_and_checkpoint(opts, workspace_dir, run_dir, env, log_handle, deadline)
    showcase = _run_logged(
        [
            str(opts.venv_python),
            "-m",
            "corsi.adapters.target.games.showcase",
            "--run-dir",
            str(run_dir),
            "--snapshot",
            root_id,
        ],
        cwd=workspace_dir,
        env=env,
        log_handle=log_handle,
        deadline=deadline,
        check=False,
    )
    passed = ckpt_ok and showcase.returncode == 0
    reason = "baseline + showcase ok" if passed else f"checkpoint_ok={ckpt_ok}, showcase_rc={showcase.returncode}"
    return _build_scenario_result(
        spec,
        report,
        passed=passed,
        reason=reason,
        duration_s=time.monotonic() - start,
        run_dir=run_dir,
        log_path=log_path,
    )


def _execute_liteagent_oci(
    spec: ScenarioSpec,
    opts: RunOptions,
    workspace_dir: Path,
    run_dir: Path,
    env: dict[str, str],
    log_handle: Any,
    deadline: float,
    start: float,
    log_path: Path,
) -> ScenarioResult:
    oci_cli = _detect_oci_cli()
    if oci_cli is None:
        return ScenarioResult(
            scenario_id=spec.scenario_id,
            category=spec.category,
            status="FAIL",
            reason="missing OCI CLI (docker/podman/nerdctl)",
            duration_s=round(time.monotonic() - start, 2),
            log_path=str(log_path),
        )
    inspect_done = _run_logged(
        [oci_cli, "image", "inspect", DEFAULT_OCI_IMAGE],
        cwd=workspace_dir,
        env=env,
        log_handle=log_handle,
        deadline=deadline,
        check=False,
    )
    if inspect_done.returncode != 0:
        return ScenarioResult(
            scenario_id=spec.scenario_id,
            category=spec.category,
            status="FAIL",
            reason=(
                f"OCI image {DEFAULT_OCI_IMAGE} not found; build with: "
                f"docker build -f containers/liteagent.Dockerfile -t {DEFAULT_OCI_IMAGE} ."
            ),
            duration_s=round(time.monotonic() - start, 2),
            log_path=str(log_path),
        )
    _run_logged(
        [oci_cli, "run", "--rm", DEFAULT_OCI_IMAGE, "liteagent-acp", "--help"],
        cwd=workspace_dir,
        env=env,
        log_handle=log_handle,
        deadline=deadline,
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    dotenv_path = workspace_dir / ".env"
    base_cmd = [
        oci_cli,
        "run",
        "--rm",
        "--entrypoint",
        "/opt/corsi-env/bin/corsi",
        "-v",
        f"{workspace_dir.resolve()}:/work",
        "-v",
        f"{run_dir.resolve()}:/out",
        "--env-file",
        str(dotenv_path.resolve()),
        DEFAULT_OCI_IMAGE,
    ]
    _run_logged(
        [*base_cmd, "plan", "--config", "/work/recipe.yaml"],
        cwd=workspace_dir,
        env=env,
        log_handle=log_handle,
        deadline=deadline,
    )
    _run_logged(
        [*base_cmd, "evaluate", "--config", "/work/recipe.yaml", "--output", "/out"],
        cwd=workspace_dir,
        env=env,
        log_handle=log_handle,
        deadline=deadline,
    )
    report, ckpt_ok = _read_report_and_checkpoint(opts, workspace_dir, run_dir, env, log_handle, deadline)
    _, final = _extract_scores_from_report(report)
    passed = ckpt_ok and final == 1.0
    reason = f"oci({DEFAULT_OCI_IMAGE}) score=1.0" if passed else f"checkpoint_ok={ckpt_ok}, final={final!r}"
    return _build_scenario_result(
        spec,
        report,
        passed=passed,
        reason=reason,
        duration_s=time.monotonic() - start,
        run_dir=run_dir,
        log_path=log_path,
        extra={"oci_cli": oci_cli, "image": DEFAULT_OCI_IMAGE},
    )


def _execute_builtin_scenario(spec: ScenarioSpec, opts: RunOptions) -> ScenarioResult:
    start = time.monotonic()
    deadline = start + opts.timeout_s
    workspace_dir = opts.scratch_root / "workspaces" / spec.scenario_id
    run_dir = opts.output_dir / "local_runs" / spec.scenario_id
    log_path = opts.output_dir / "logs" / f"{spec.scenario_id}.log"
    workspace_dir.parent.mkdir(parents=True, exist_ok=True)
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = build_clean_env(opts.credentials, xdg_root=opts.scratch_root / "xdg" / spec.scenario_id)
    corsi = str(opts.venv_corsi)

    try:
        with log_path.open("w", encoding="utf-8") as log_handle:
            if spec.kind == "game_group":
                return ScenarioResult(
                    scenario_id=spec.scenario_id,
                    category=spec.category,
                    status="FAIL",
                    reason="game-group-evolve requires manual containerized Landlock run (see real-smoke-scenarios.md)",
                    duration_s=round(time.monotonic() - start, 2),
                    log_path=str(log_path),
                )
            recipe_path = _prepare_scenario_workspace(spec, opts, workspace_dir, env, log_handle, deadline)
            if spec.kind == "game_baseline":
                return _execute_game_baseline(
                    spec, opts, workspace_dir, recipe_path, run_dir, env, log_handle, deadline, start, log_path
                )
            if spec.scenario_id == "agent-liteagent-oci":
                return _execute_liteagent_oci(
                    spec, opts, workspace_dir, run_dir, env, log_handle, deadline, start, log_path
                )

            if spec.scenario_id in ("agent-hello", "agent-init-gepa"):
                _run_logged(
                    [corsi, "doctor", "--config", str(recipe_path)],
                    cwd=workspace_dir,
                    env=env,
                    log_handle=log_handle,
                    deadline=deadline,
                )
            if spec.scenario_id == "workspace-custom-sdk":
                _run_logged(
                    [corsi, "doctor", "--config", str(recipe_path), "--components"],
                    cwd=workspace_dir,
                    env=env,
                    log_handle=log_handle,
                    deadline=deadline,
                )
            _run_logged(
                [corsi, "plan", "--config", str(recipe_path)],
                cwd=workspace_dir,
                env=env,
                log_handle=log_handle,
                deadline=deadline,
            )

            cache_args = ["--dataset-cache", str(opts.dataset_cache)] if opts.dataset_cache else []
            if spec.default_rounds == 0 and spec.scenario_id in (
                "agent-hello",
                "agent-liteagent-oci",
                "agent-jiuwenswarm",
            ):
                _run_logged(
                    [corsi, "evaluate", "--config", str(recipe_path), "--output", str(run_dir), *cache_args],
                    cwd=workspace_dir,
                    env=env,
                    log_handle=log_handle,
                    deadline=deadline,
                )
                resume_ok = True
            else:
                _run_logged(
                    [
                        corsi,
                        "run",
                        "--config",
                        str(recipe_path),
                        "--output",
                        str(run_dir),
                        "--audit-final",
                        *cache_args,
                    ],
                    cwd=workspace_dir,
                    env=env,
                    log_handle=log_handle,
                    deadline=deadline,
                )
                resume_ok = True
                if spec.scenario_id == "agent-init-gepa":
                    res = _run_logged(
                        [corsi, "run", "--resume", "--output", str(run_dir), "--audit-final", *cache_args],
                        cwd=workspace_dir,
                        env=env,
                        log_handle=log_handle,
                        deadline=deadline,
                        check=False,
                    )
                    resume_ok = res.returncode == 0

            report, ckpt_ok = _read_report_and_checkpoint(opts, workspace_dir, run_dir, env, log_handle, deadline)
            extra: dict[str, Any] | None = None
            if spec.scenario_id == "agent-init-gepa":
                versions = report.get("versions") if isinstance(report.get("versions"), list) else []
                selected = report.get("selected_version")
                if (selected and selected != report.get("root_id")) or len(versions) > 1:
                    transfer_dir = opts.output_dir / "local_runs" / f"{spec.scenario_id}-transfer"
                    tr_done = _run_logged(
                        [
                            corsi,
                            "evaluate",
                            "--from-run",
                            str(run_dir),
                            "--config",
                            str(recipe_path),
                            "--output",
                            str(transfer_dir),
                            *cache_args,
                        ],
                        cwd=workspace_dir,
                        env=env,
                        log_handle=log_handle,
                        deadline=deadline,
                        check=False,
                    )
                    extra = {"transfer_rc": tr_done.returncode}
                    if tr_done.returncode != 0:
                        resume_ok = False
            passed, reason = evaluate_scenario_outcome(
                spec.scenario_id,
                report,
                checkpoint_ok=ckpt_ok,
                resume_ok=resume_ok,
            )
            return _build_scenario_result(
                spec,
                report,
                passed=passed,
                reason=reason,
                duration_s=time.monotonic() - start,
                run_dir=run_dir,
                log_path=log_path,
                extra=extra,
            )
    except Exception as exc:  # noqa: BLE001
        return ScenarioResult(
            scenario_id=spec.scenario_id,
            category=spec.category,
            status="FAIL",
            reason=f"{type(exc).__name__}: {exc}",
            duration_s=round(time.monotonic() - start, 2),
            run_dir=str(run_dir) if run_dir.exists() else None,
            log_path=str(log_path),
        )


def _execute_custom_recipe(recipe_source: Path, opts: RunOptions) -> ScenarioResult:
    start = time.monotonic()
    deadline = start + opts.timeout_s
    stem = _CUSTOM_ID_CLEAN_RE.sub("-", recipe_source.stem).strip("-") or "recipe"
    scenario_id = f"custom-{stem}"
    spec = ScenarioSpec(
        scenario_id=scenario_id,
        category="custom",
        default_rounds=opts.max_attempts if opts.max_attempts is not None else 1,
        kind="custom",
        source=str(recipe_source),
        requires_llm=True,
        summary=f"Ad-hoc custom recipe {recipe_source.name}",
    )
    workspace_dir = opts.scratch_root / "workspaces" / scenario_id
    run_dir = opts.output_dir / "local_runs" / scenario_id
    log_path = opts.output_dir / "logs" / f"{scenario_id}.log"
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = build_clean_env(opts.credentials, xdg_root=opts.scratch_root / "xdg" / scenario_id)

    try:
        resolved = recipe_source.expanduser().resolve()
        if not resolved.is_file():
            raise FileNotFoundError(f"custom recipe not found: {resolved}")
        shutil.copytree(resolved.parent, workspace_dir, dirs_exist_ok=True)
        local_recipe = workspace_dir / resolved.name
        raw_doc = yaml.safe_load(local_recipe.read_text(encoding="utf-8")) or {}
        target_kind = (raw_doc.get("target") or {}).get("kind") if isinstance(raw_doc.get("target"), dict) else None
        if target_kind == "workspace":
            patch_workspace_recipe(
                local_recipe,
                opts.credentials,
                max_attempts=opts.max_attempts,
                token_limit=opts.token_limit,
                cost_limit=opts.cost_limit,
            )
        else:
            patch_agent_recipe(
                local_recipe,
                preset=opts.preset,
                max_attempts=opts.max_attempts,
                token_limit=opts.token_limit,
                cost_limit=opts.cost_limit,
            )
            _write_agent_dotenv(workspace_dir, opts.credentials)

        with log_path.open("w", encoding="utf-8") as log_handle:
            corsi = str(opts.venv_corsi)
            _run_logged(
                [corsi, "plan", "--config", str(local_recipe)],
                cwd=workspace_dir,
                env=env,
                log_handle=log_handle,
                deadline=deadline,
            )
            cache_args = ["--dataset-cache", str(opts.dataset_cache)] if opts.dataset_cache else []
            _run_logged(
                [corsi, "run", "--config", str(local_recipe), "--output", str(run_dir), "--audit-final", *cache_args],
                cwd=workspace_dir,
                env=env,
                log_handle=log_handle,
                deadline=deadline,
            )
            report, ckpt_ok = _read_report_and_checkpoint(opts, workspace_dir, run_dir, env, log_handle, deadline)
            passed, reason = evaluate_scenario_outcome(scenario_id, report, checkpoint_ok=ckpt_ok)
            return _build_scenario_result(
                spec,
                report,
                passed=passed,
                reason=reason,
                duration_s=time.monotonic() - start,
                run_dir=run_dir,
                log_path=log_path,
            )
    except Exception as exc:  # noqa: BLE001
        return ScenarioResult(
            scenario_id=scenario_id,
            category="custom",
            status="FAIL",
            reason=f"{type(exc).__name__}: {exc}",
            duration_s=round(time.monotonic() - start, 2),
            run_dir=str(run_dir) if run_dir.exists() else None,
            log_path=str(log_path),
        )


def _check_lab_nonempty(venv_python: Path, output_dir: Path, creds: ModelCredentials) -> dict[str, Any]:
    local_runs = output_dir / "local_runs"
    if not local_runs.is_dir() or not any(local_runs.iterdir()):
        return {"status": "SKIPPED", "reason": "no run directories generated"}
    code = f"""
import json, threading, urllib.request
from pathlib import Path
from corsi.lab.server import make_server
from corsi.lab.tools.rsi_lab_api import load_ownership

server = make_server(Path({str(output_dir)!r}), port=0)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
try:
    base = f"http://127.0.0.1:{{server.server_address[1]}}"
    with urllib.request.urlopen(base + "/api/runs", timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        print(json.dumps({{"success": bool(data.get("success")), "count": len(data.get("runs") or [])}}))
finally:
    server.shutdown()
    server.server_close()
    load_ownership().release_all()
"""
    env = build_clean_env(creds)
    done = subprocess.run(
        [str(venv_python), "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
        check=False,
    )
    if done.returncode != 0:
        return {"status": "FAIL", "reason": (done.stderr or done.stdout).strip()[:300]}
    payload = json.loads(done.stdout.strip().splitlines()[-1])
    ok = bool(payload.get("success")) and int(payload.get("count") or 0) > 0
    return {
        "status": "PASS" if ok else "FAIL",
        "count": int(payload.get("count") or 0),
        "reason": f"discovered {payload.get('count')} run(s)" if ok else "Lab /api/runs returned empty",
    }


def _resolve_candidate_python(
    *,
    python_arg: Path | None,
    wheel_arg: Path | None,
    scratch_root: Path,
    online: bool,
) -> tuple[Path, Path]:
    if python_arg is not None:
        py = Path(os.path.abspath(python_arg.expanduser()))
        if not py.is_file():
            raise FileNotFoundError(f"--python executable not found: {py}")
        corsi = py.parent / "corsi"
        if not corsi.is_file():
            raise FileNotFoundError(f"corsi CLI not found alongside {py}: {corsi}")
        return py, corsi
    if wheel_arg is None or not wheel_arg.expanduser().is_file():
        raise FileNotFoundError("Pass either --python <venv-python> or an existing --wheel <path.whl>")
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        raise RuntimeError("uv executable not found on PATH; cannot create candidate venv")
    venv_dir = scratch_root / "candidate-venv"
    venv_flags = ["--offline"] if not online else []
    install_flags = ["--offline"] if not online else ["--no-cache"]
    subprocess.run([uv_bin, "venv", *venv_flags, str(venv_dir)], check=True)
    py = venv_dir / "bin" / "python"
    corsi = venv_dir / "bin" / "corsi"
    subprocess.run(
        [uv_bin, "pip", "install", *install_flags, "--python", str(py), str(wheel_arg.resolve())],
        check=True,
    )
    return py, corsi


def render_receipt_markdown(summary: dict[str, Any]) -> str:
    """Render a compact Markdown receipt table from summary.json payload."""
    lines = [
        "# Stage 2 (L6) Real-Smoke Receipt",
        "",
        "| Scenario | Category | Status | Baseline | Final | Versions | Duration (s) | Reason |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for item in summary.get("results") or []:
        if not isinstance(item, dict):
            continue
        lines.append(
            "| {sid} | {cat} | {status} | {base} | {final} | {ver} | {dur} | {reason} |".format(
                sid=item.get("scenario_id"),
                cat=item.get("category"),
                status=item.get("status"),
                base="-" if item.get("baseline_score") is None else item.get("baseline_score"),
                final="-" if item.get("final_score") is None else item.get("final_score"),
                ver=item.get("version_count") or 0,
                dur=item.get("duration_s") or 0.0,
                reason=str(item.get("reason") or "").replace("|", "/"),
            )
        )
    global_checks = summary.get("global_checks") if isinstance(summary.get("global_checks"), dict) else {}
    secret_check = global_checks.get("secret_scan") if isinstance(global_checks.get("secret_scan"), dict) else {}
    lab_check = global_checks.get("corsi_lab") if isinstance(global_checks.get("corsi_lab"), dict) else {}
    lines.extend(
        [
            "",
            f"- **Secret scan**: `{secret_check.get('status', 'SKIPPED')}` — {secret_check.get('reason', '')}",
            f"- **corsi-lab non-empty**: `{lab_check.get('status', 'SKIPPED')}` — {lab_check.get('reason', '')}",
        ]
    )
    return "\n".join(lines) + "\n"


def execute_smoke_batch(
    opts: RunOptions,
    selected_ids: list[str],
    *,
    custom_recipes: list[Path],
    workers: int,
    skip_lab_check: bool = False,
    skip_reasons: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run selected scenarios concurrently, perform global checks, and write receipts."""
    opts.output_dir.mkdir(parents=True, exist_ok=True)
    selected_specs = [SPEC_BY_ID[sid] for sid in selected_ids if sid in SPEC_BY_ID]
    selected_set = set(selected_ids)

    executed: list[ScenarioResult] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(_execute_builtin_scenario, spec, opts) for spec in selected_specs]
        for recipe_path in custom_recipes:
            futures.append(pool.submit(_execute_custom_recipe, recipe_path, opts))
        for future in futures:
            executed.append(future.result())

    by_id = {result.scenario_id: result for result in executed}
    ordered_results: list[ScenarioResult] = []
    for spec in SCENARIO_SPECS:
        if spec.scenario_id in selected_set and spec.scenario_id in by_id:
            ordered_results.append(by_id[spec.scenario_id])
        else:
            ordered_results.append(
                ScenarioResult(
                    scenario_id=spec.scenario_id,
                    category=spec.category,
                    status="SKIPPED",
                    reason=(skip_reasons or {}).get(spec.scenario_id, "not selected"),
                )
            )
    for result in executed:
        if result.category == "custom":
            ordered_results.append(result)

    secrets_to_scan = [opts.credentials.api_key]
    if opts.sentinel_secret:
        secrets_to_scan.append(opts.sentinel_secret)
    leaks = scan_plaintext_secrets([opts.output_dir / "local_runs", opts.output_dir / "logs"], secrets_to_scan)
    secret_check = {
        "status": "FAIL" if leaks else "PASS",
        "hits": leaks,
        "reason": f"plaintext secret found in {len(leaks)} file(s)" if leaks else "0 plaintext secret hits",
    }
    if skip_lab_check:
        lab_check: dict[str, Any] = {"status": "SKIPPED", "reason": "skipped via --skip-lab-check"}
    else:
        lab_check = _check_lab_nonempty(opts.venv_python, opts.output_dir, opts.credentials)

    overall_ok = (
        all(item.status != "FAIL" for item in executed)
        and secret_check.get("status") != "FAIL"
        and lab_check.get("status") != "FAIL"
    )
    summary = {
        "overall": "PASS" if overall_ok else "FAIL",
        "credentials": opts.credentials.redacted_summary(),
        "selected": selected_ids,
        "workers": max(1, workers),
        "global_checks": {
            "secret_scan": secret_check,
            "corsi_lab": lab_check,
        },
        "results": [asdict(item) for item in ordered_results],
    }
    summary_json = json.dumps(summary, indent=2, ensure_ascii=False) + "\n"
    (opts.output_dir / "summary.json").write_text(summary_json, encoding="utf-8")
    (opts.output_dir / "receipt.md").write_text(render_receipt_markdown(summary), encoding="utf-8")
    return summary


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CO-RSI Stage 2 (L6) real-smoke helper (probe + parallel run).")
    sub = parser.add_subparsers(dest="command", required=True)

    probe_p = sub.add_parser("probe", help="Inspect host, artifacts, and credential readiness without leaking secrets.")
    probe_p.add_argument("--dist-dir", type=Path, default=Path(DEFAULT_DIST_DIR))
    probe_p.add_argument("--wheel", type=Path)
    probe_p.add_argument("--examples-dir", type=Path)
    probe_p.add_argument("--python", type=Path)
    probe_p.add_argument("--env-file", type=Path)
    probe_p.add_argument("--dataset-cache", type=Path)

    run_p = sub.add_parser("run", help="Run selected smoke scenarios concurrently against an existing candidate wheel.")
    run_p.add_argument("--wheel", type=Path)
    run_p.add_argument("--python", type=Path)
    run_p.add_argument("--examples-dir", type=Path)
    run_p.add_argument("--scenarios", default="by-category")
    run_p.add_argument("--custom-recipe", type=Path, action="append", default=[])
    run_p.add_argument("--preset")
    run_p.add_argument("--max-attempts", type=int)
    run_p.add_argument("--workers", type=int, default=DEFAULT_WORKERS)
    run_p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    run_p.add_argument("--token-limit", type=int)
    run_p.add_argument("--cost-limit", type=float)
    run_p.add_argument("--env-file", type=Path)
    run_p.add_argument("--dataset-cache", type=Path)
    run_p.add_argument("--output-dir", type=Path)
    run_p.add_argument("--skip-lab-check", action="store_true")
    run_p.add_argument("--online", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    logger = logging.getLogger("real_smoke_helper")
    args = _build_parser().parse_args(argv)
    if args.command == "probe":
        payload = probe_environment(
            dist_dir=args.dist_dir,
            wheel=args.wheel,
            examples_dir=args.examples_dir,
            python_path=args.python,
            env_file=args.env_file,
            dataset_cache=args.dataset_cache,
        )
        logger.info("%s", json.dumps(payload, indent=2, ensure_ascii=False))
        return 0

    host_caps = _probe_host_capabilities()
    host_avail = {
        spec.scenario_id: host_capability_availability(
            spec,
            node_ok=host_caps["node_ok"],
            is_linux_x86_64=host_caps["is_linux_x86_64"],
            oci_cli=host_caps["oci_cli"],
            has_landlock=host_caps["has_landlock"],
        )
        for spec in SCENARIO_SPECS
    }
    selected, skip_reasons = resolve_scenarios_for_host(args.scenarios, host_avail)
    creds = load_credentials(env_file=args.env_file)
    output_dir = (
        args.output_dir.expanduser().resolve()
        if args.output_dir
        else Path(tempfile.mkdtemp(prefix="corsi-real-smoke-out-"))
    )
    with tempfile.TemporaryDirectory(prefix="corsi-real-smoke-ws-") as scratch:
        scratch_root = Path(scratch)
        py, corsi = _resolve_candidate_python(
            python_arg=args.python,
            wheel_arg=args.wheel,
            scratch_root=scratch_root,
            online=args.online,
        )
        opts = RunOptions(
            venv_python=py,
            venv_corsi=corsi,
            examples_dir=_discover_examples_dir(
                args.wheel.expanduser().resolve().parent if args.wheel else Path("dist"),
                args.examples_dir,
            ),
            scratch_root=scratch_root,
            output_dir=output_dir,
            credentials=creds,
            preset=args.preset,
            max_attempts=args.max_attempts,
            timeout_s=args.timeout,
            token_limit=args.token_limit,
            cost_limit=args.cost_limit,
            dataset_cache=args.dataset_cache.expanduser().resolve() if args.dataset_cache else None,
            sentinel_secret=os.environ.get(SENTINEL_ENV_NAME),
        )
        summary = execute_smoke_batch(
            opts,
            selected,
            custom_recipes=list(args.custom_recipe),
            workers=args.workers,
            skip_lab_check=args.skip_lab_check,
            skip_reasons=skip_reasons,
        )
    logger.info("%s", render_receipt_markdown(summary).rstrip("\n"))
    logger.info("\nSummary written to: %s", output_dir / "summary.json")
    return 0 if summary.get("overall") == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
