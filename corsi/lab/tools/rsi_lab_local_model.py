# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic LocalModelRunner protocol, base class, registry, orchestration, and host probes for RSI Lab."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

MODEL_PREFIX = "model:"
MODEL_MANIFEST = "rsi-lab-model.yaml"
MODEL_INPUT_FILENAME = "model.json"
RUNNER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")

# Built-in local model runner plugins shipped as sibling flat modules under corsi/lab/tools/.
# Official templates registered in corsi/application/catalog/catalog.yaml["models"] MUST statically declare
# their runner here; runtime register_runner() is reserved for unit tests and external plugins.
BUILTIN_RUNNERS: dict[str, str] = {}

_REGISTRY_LOCK = threading.RLock()
_RUNNERS: dict[str, LocalModelRunner] = {}


@runtime_checkable
class LocalModelRunner(Protocol):
    """Protocol implemented by local host/accelerator model runners registered into RSI Lab."""

    runner_id: str

    def catalog(self, core: Any, runtime: Path, key: str, manifest: dict[str, Any]) -> dict[str, Any]:
        """Build the catalog entry metadata exposed by RSI Lab."""
        ...

    def configuration(
        self,
        core: Any,
        runtime: Path,
        payload: dict[str, Any],
        manifest: dict[str, Any],
    ) -> dict[str, Any]:
        """Validate and normalize form configuration into runner settings."""
        ...

    def start(
        self,
        core: Any,
        root: Path,
        runtime: Path,
        run_root: Path,
        run_name: str,
        experiment: str,
        descriptor: dict[str, Any],
        manifest: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Inspect readiness (dry_run) or launch/resume a local model training run."""
        ...

    def read_projection(self, core: Any, run_root: Path) -> dict[str, Any]:
        """Optional hook projecting run archive metrics/attempts/events for Lab views."""
        ...

    def overview_config(self, core: Any, root: Path, host: Path, model_meta: dict[str, Any]) -> dict[str, Any]:
        """Optional hook enriching overview configuration metadata (e.g., primary_metric)."""
        ...

    def phase(
        self,
        core: Any,
        run_root: Path,
        run_dir: Path | None,
        status: str,
        archive: dict[str, Any],
        job: dict[str, Any] | None,
        model_meta: dict[str, Any],
    ) -> dict[str, Any]:
        """Optional hook overriding run phase label and stage status fields."""
        ...

    def can_resume(
        self,
        core: Any,
        archive: dict[str, Any],
        job: dict[str, Any] | None,
        execution_status: str,
    ) -> bool:
        """Optional hook reporting whether an interrupted/stopped model run can be resumed."""
        ...


class BaseLocalModelRunner:
    """Convenience base class with safe default no-op implementations for optional lifecycle hooks."""

    runner_id: str = ""

    def catalog(self, core: Any, runtime: Path, key: str, manifest: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    def configuration(
        self,
        core: Any,
        runtime: Path,
        payload: dict[str, Any],
        manifest: dict[str, Any],
    ) -> dict[str, Any]:
        raise NotImplementedError

    def start(
        self,
        core: Any,
        root: Path,
        runtime: Path,
        run_root: Path,
        run_name: str,
        experiment: str,
        descriptor: dict[str, Any],
        manifest: dict[str, Any],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        raise NotImplementedError

    @staticmethod
    def read_projection(core: Any, run_root: Path) -> dict[str, Any]:
        return {}

    @staticmethod
    def overview_config(core: Any, root: Path, host: Path, model_meta: dict[str, Any]) -> dict[str, Any]:
        return {}

    @staticmethod
    def phase(
        core: Any,
        run_root: Path,
        run_dir: Path | None,
        status: str,
        archive: dict[str, Any],
        job: dict[str, Any] | None,
        model_meta: dict[str, Any],
    ) -> dict[str, Any]:
        return {}

    @staticmethod
    def can_resume(
        core: Any,
        archive: dict[str, Any],
        job: dict[str, Any] | None,
        execution_status: str,
    ) -> bool:
        return False


def is_model_ref(value: Any) -> bool:
    """Return True if value is a catalog or experiment identifier under the model namespace."""
    return isinstance(value, str) and value.startswith(MODEL_PREFIX)


def register_runner(runner: LocalModelRunner) -> None:
    """Register a validated LocalModelRunner instance in this tool module's registry."""
    runner_id = getattr(runner, "runner_id", None)
    if not isinstance(runner_id, str) or not RUNNER_ID_RE.fullmatch(runner_id):
        raise ValueError(f"Invalid runner_id: {runner_id!r} (expected ^[a-z][a-z0-9_-]{{1,63}}$)")
    for method_name in ("catalog", "configuration", "start"):
        if not callable(getattr(runner, method_name, None)):
            raise TypeError(f"LocalModelRunner {runner_id!r} must implement callable {method_name}()")
    with _REGISTRY_LOCK:
        _RUNNERS[runner_id] = runner


def unregister_runner(runner_id: str) -> None:
    """Remove a runner from the in-memory registry if present."""
    with _REGISTRY_LOCK:
        _RUNNERS.pop(runner_id, None)


def get_runner(runner_id: str) -> LocalModelRunner | None:
    """Return an already-registered runner by ID without lazy loading."""
    with _REGISTRY_LOCK:
        return _RUNNERS.get(runner_id)


def registered_runners() -> dict[str, LocalModelRunner]:
    """Return a shallow copy of currently registered local model runners."""
    with _REGISTRY_LOCK:
        return dict(_RUNNERS)


def known_runner_ids() -> frozenset[str]:
    """Return all runner IDs currently registered or declared in BUILTIN_RUNNERS."""
    with _REGISTRY_LOCK:
        return frozenset(_RUNNERS) | frozenset(BUILTIN_RUNNERS)


def _extract_runner(module: Any, runner_id: str) -> LocalModelRunner | None:
    candidate = getattr(module, "RUNNER_INSTANCE", None)
    if candidate is None and callable(getattr(module, "create_runner", None)):
        candidate = module.create_runner()
    if candidate is None and isinstance(module, LocalModelRunner):
        candidate = module
    if candidate is None or getattr(candidate, "runner_id", None) != runner_id:
        return None
    register_runner(candidate)
    return candidate


def resolve_runner(runner_id: str) -> LocalModelRunner | None:
    """Resolve a runner from the in-memory registry or a declared built-in sibling module."""
    if not runner_id:
        return None
    with _REGISTRY_LOCK:
        existing = _RUNNERS.get(runner_id)
        if existing is not None:
            return existing
        filename = BUILTIN_RUNNERS.get(runner_id)
        if not filename:
            return None
        module_path = Path(__file__).with_name(filename)
        if not module_path.is_file():
            return None
        digest = hashlib.sha256(str(module_path.resolve()).encode("utf-8")).hexdigest()[:16]
        module_name = f"rsi_lab_model_{runner_id.replace('-', '_')}_{digest}"
        module = sys.modules.get(module_name)
        if module is None:
            spec = importlib.util.spec_from_file_location(module_name, module_path)
            if spec is None or spec.loader is None:
                return None
            loaded = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(loaded)
            module = sys.modules.setdefault(module_name, loaded)
        return _extract_runner(module, runner_id)


def parse_model_manifest(path: Path, data: Any) -> dict[str, Any]:
    """Validate an ``rsi-lab-model.yaml`` manifest payload and return normalized metadata."""
    if not isinstance(data, dict):
        raise ValueError(f"模型模板清单须为 YAML 映射：{path}")
    runner_id = data.get("runner")
    if not isinstance(runner_id, str) or not RUNNER_ID_RE.fullmatch(runner_id):
        raise ValueError(f"模型模板缺少合法 runner 标识：{path}")
    title = data.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError(f"模型模板缺少 title：{path}")
    optimization_object = data.get("optimization_object", "model")
    if optimization_object != "model":
        raise ValueError(f"模型模板 optimization_object 必须为 'model'：{path}")
    recipe_rel = data.get("recipe")
    if recipe_rel is not None:
        if not isinstance(recipe_rel, str) or not recipe_rel.strip():
            raise ValueError(f"模型模板 recipe 须为非空相对路径：{path}")
        recipe = (path.parent / recipe_rel).resolve()
        if (
            not recipe.is_relative_to(path.parent.resolve())
            or recipe.suffix.lower() not in (".yaml", ".yml")
            or not recipe.is_file()
        ):
            raise ValueError(f"模型模板的 Recipe 不可用：{recipe}")
    normalized = dict(data)
    normalized["title"] = title.strip()
    normalized["optimization_object"] = "model"
    return normalized


def model_templates(core: Any, root: Path) -> tuple[dict[str, tuple[Path, Path]], list[str]]:
    """Discover registered model template manifests across configured runtime roots."""
    templates: dict[str, tuple[Path, Path]] = {}
    roots, warnings = core.artifact_runtime_roots(root)
    for runtime in roots:
        examples = runtime / "examples"
        scenarios = (examples if examples.is_dir() else runtime / "scenarios").resolve()
        catalog = runtime / core.OFFICIAL_CASES
        if catalog.is_file():
            models_map = core.official_cases(runtime).get("models") or {}
            paths = (runtime / relative for relative in models_map.values() if isinstance(relative, str))
        else:
            paths = scenarios.glob(f"*/{MODEL_MANIFEST}")
        for path in sorted(paths):
            if not path.is_file():
                continue
            if not core.SAFE_NAME_RE.fullmatch(path.parent.name) or not path.resolve().is_relative_to(scenarios):
                continue
            key = f"{MODEL_PREFIX}{path.parent.name}"
            templates.setdefault(key, (runtime, path))
    return templates, warnings


def load_model_template(core: Any, path: Path) -> tuple[Path, dict[str, Any]]:
    """Load and validate one model manifest file along with its optional recipe path."""
    raw = core.parse_experiment_yaml(path.read_text(encoding="utf-8"))
    try:
        manifest = parse_model_manifest(path, raw)
    except ValueError as exc:
        raise core.LabError("MODEL_TEMPLATE", str(exc)) from exc
    recipe_rel = manifest.get("recipe")
    source = (path.parent / recipe_rel).resolve() if isinstance(recipe_rel, str) else path
    return source, manifest


def model_template(core: Any, root: Path, key: str) -> tuple[Path, Path, dict[str, Any]]:
    """Resolve one model template key into ``(runtime_root, source_path, manifest)``."""
    templates, _ = model_templates(core, root)
    template = templates.get(key)
    if template is None:
        raise core.LabError("MODEL_TEMPLATE", f"未找到已注册的模型模板：{key}")
    runtime, path = template
    source, manifest = load_model_template(core, path)
    return runtime, source, manifest


def list_model_templates(core: Any, root: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Collect normalized catalog rows and non-fatal warnings for registered model templates."""
    rows: list[dict[str, Any]] = []
    try:
        templates, warnings = model_templates(core, root)
    except (core.LabError, OSError, ValueError, TypeError) as exc:
        return rows, [str(exc)]
    for key, (runtime, path) in templates.items():
        try:
            _, manifest = load_model_template(core, path)
            runner_id = str(manifest.get("runner") or "")
            runner = resolve_runner(runner_id)
            if runner is None:
                warnings.append(f"{key}: 模型 Runner {runner_id!r} 未注册")
                continue
            raw_row = runner.catalog(core, runtime, key, manifest)
            row = dict(raw_row) if isinstance(raw_row, dict) else {}
            benchmark = key.removeprefix(MODEL_PREFIX)
            label = manifest.get("title") or benchmark
            rows.append(
                {
                    "path": key,
                    "name": label,
                    "benchmark": benchmark,
                    "scenario_label": label,
                    "optimization_objects": ["model"],
                    "configuration_kind": "model_runner",
                    "runner": runner_id,
                    **row,
                }
            )
        except (core.LabError, OSError, ValueError, TypeError, AttributeError) as exc:
            warnings.append(f"{key}: {exc}")
    return rows, warnings


def model_descriptor(core: Any, root: Path, name: str) -> Path:
    """Return the workspace config file path for a saved model experiment."""
    state = core.lab_state_dir(root).resolve()
    directory = (state / "model-configs").resolve()
    if directory.parent != state:
        raise core.LabError("MODEL_CONFIG", "模型配置目录超出实验室工作区")
    return directory / f"{core.safe_name(name, '实验名')}.json"


def create_model_experiment(core: Any, root: Path, payload: dict[str, Any]) -> dict[str, Any]:
    """Validate, preview, or persist a model-runner experiment configuration."""
    action = payload.get("action")
    if action not in (None, "", "preview-yaml"):
        raise core.LabError("MODEL_CONFIG", "模型模板仅支持表单配置与 YAML 预览")
    name = core.safe_name(payload.get("name"), "实验名")
    template = str(payload.get("base") or "")
    runtime, _, manifest = model_template(core, root, template)
    runner_id = str(manifest.get("runner") or "")
    runner = resolve_runner(runner_id)
    if runner is None:
        raise core.LabError("MODEL_RUNNER_UNAVAILABLE", f"模型 Runner 未注册或不可用：{runner_id}")
    values = runner.configuration(core, runtime, payload, manifest)
    result: dict[str, Any] = {
        "success": True,
        "path": f"{MODEL_PREFIX}{name}",
        "chain": [template],
        "preview": action == "preview-yaml",
    }
    if isinstance(values, dict) and "scope" in values:
        result["surface"] = values.get("scope")
    if result.get("preview"):
        return {
            **result,
            "content": core.yaml_module().safe_dump(values, allow_unicode=True, sort_keys=False),
        }
    descriptor = model_descriptor(core, root, name)
    with core.control_job_update():
        if descriptor.exists() and not payload.get("overwrite"):
            raise core.LabError("EXPERIMENT_EXISTS", f"模型实验配置已存在：{name}")
        core.write_managed_json(
            descriptor,
            {
                "template": template,
                "runner": runner_id,
                "overrides": values,
                "scenario_label": manifest.get("title"),
            },
        )
    return result


def start_model_run(
    core: Any,
    root: Path,
    run_name: str,
    experiment: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Enforce confirmation/config-drift invariants and delegate run startup to the resolved runner."""
    dry_run = bool(payload.get("dry_run", True))
    if not dry_run and payload.get("confirm") is not True:
        raise core.LabError("CONFIRM_REQUIRED", "启动真实运行需要 confirm=true")
    run_root = core.local_runs_dir(root) / run_name
    if run_root.resolve().parent != core.local_runs_dir(root).resolve():
        raise core.LabError("MODEL_RUN_PATH", "模型运行目录超出工作区")
    if (run_root / "input" / "artifact.json").is_file():
        raise core.LabError("RUN_EXISTS", "运行名已绑定到另一份实验配置")
    configured = core.read_managed_json(model_descriptor(core, root, experiment.removeprefix(MODEL_PREFIX)))
    frozen = core.read_managed_json(run_root / "input" / MODEL_INPUT_FILENAME)
    if isinstance(frozen, dict):
        if frozen.get("experiment") != experiment:
            raise core.LabError("RUN_EXISTS", "运行名已绑定到另一份模型实验配置")
        if not payload.get("resume") and isinstance(configured, dict):
            if any(configured.get(key) != frozen.get(key) for key in ("template", "overrides")):
                raise core.LabError("RUN_EXISTS", "运行配置已变化，请使用新的运行名")
        configured = frozen
    if not isinstance(configured, dict):
        raise core.LabError("MODEL_CONFIG", f"模型实验配置不存在：{experiment}")
    runtime, _, manifest = model_template(core, root, str(configured.get("template") or ""))
    runner_id = str(manifest.get("runner") or configured.get("runner") or "")
    runner = resolve_runner(runner_id)
    if runner is None:
        raise core.LabError("MODEL_RUNNER_UNAVAILABLE", f"模型 Runner 未注册或不可用：{runner_id}")
    return runner.start(
        core,
        root,
        runtime,
        run_root,
        run_name,
        experiment,
        configured,
        manifest,
        payload,
    )


def apply_list_projection(
    core: Any,
    job: dict[str, Any] | None,
    saved: dict[str, Any],
    row: dict[str, Any],
) -> dict[str, Any]:
    """Merge runner projection data into a run-list summary row if the runner exposes read_projection."""
    if (job or {}).get("kind") != "model":
        return saved
    runner = resolve_runner(str((job or {}).get("runner") or ""))
    read_projection = getattr(runner, "read_projection", None)
    run_root = (job or {}).get("run_root")
    if callable(read_projection) and run_root:
        projected = read_projection(core, Path(str(run_root)))
        if isinstance(projected, dict):
            merged = {**saved, **projected}
            row["has_archive"] = bool(row.get("has_archive") or merged.get("run_id"))
            row["has_result"] = bool(row.get("has_result") or merged.get("result") is not None)
            return merged
    return saved


def enrich_overview(
    core: Any,
    root: Path,
    host: Path,
    job: dict[str, Any],
    model_meta: dict[str, Any],
    config: dict[str, Any],
    recorded: dict[str, Any],
    primary_metric: str | None,
) -> tuple[str | None, str | None, dict[str, Any], dict[str, Any], str | None]:
    """Resolve scenario metadata and optional runner overview overrides for a model run."""
    template = str(model_meta.get("template") or "")
    scenario = template.removeprefix(MODEL_PREFIX)
    scenario_label = model_meta.get("scenario_label")
    if not scenario_label:
        try:
            _, _, manifest = model_template(core, root, template)
            scenario_label = manifest.get("title")
        except (core.LabError, OSError, ValueError, TypeError):
            pass
    model_overrides = model_meta.get("overrides") if isinstance(model_meta.get("overrides"), dict) else {}
    if not config and model_overrides:
        config = {"loop": model_overrides}
    runner = resolve_runner(str(model_meta.get("runner") or job.get("runner") or ""))
    overview_hook = getattr(runner, "overview_config", None)
    if callable(overview_hook):
        extra = overview_hook(core, root, host, model_meta)
        if isinstance(extra, dict):
            if isinstance(extra.get("config"), dict):
                config = extra.get("config") or {}
            if isinstance(extra.get("recorded"), dict):
                recorded = extra.get("recorded") or {}
            primary_metric = extra.get("primary_metric", primary_metric)
            scenario_label = extra.get("scenario_label", scenario_label)
    return scenario, scenario_label, config, recorded, primary_metric


def apply_describe_projection(
    core: Any,
    run_root: Path,
    job: dict[str, Any] | None,
    archive: dict[str, Any],
) -> None:
    """Apply runner projection onto run detail archive when kind == 'model'."""
    if (job or {}).get("kind") != "model":
        return
    runner = resolve_runner(str((job or {}).get("runner") or ""))
    read_projection = getattr(runner, "read_projection", None)
    if callable(read_projection):
        projected = read_projection(core, run_root)
        if isinstance(projected, dict):
            archive.update(projected)


def apply_describe_phase(
    core: Any,
    run_root: Path,
    run_dir: Path | None,
    status: str,
    archive: dict[str, Any],
    job: dict[str, Any] | None,
    phase: dict[str, Any],
) -> None:
    """Apply optional runner phase metadata onto run detail phase info."""
    if (job or {}).get("kind") != "model":
        return
    runner = resolve_runner(str((job or {}).get("runner") or ""))
    phase_hook = getattr(runner, "phase", None)
    if callable(phase_hook):
        model_meta = core.read_managed_json(run_root / "input" / MODEL_INPUT_FILENAME) or {}
        extra_phase = phase_hook(core, run_root, run_dir, status, archive, job, model_meta)
        if isinstance(extra_phase, dict):
            phase.update(extra_phase)


def can_resume_run(
    core: Any,
    archive: dict[str, Any],
    job: dict[str, Any] | None,
    execution_status: str,
) -> bool:
    """Ask the resolved model runner whether the given run is resumable."""
    if (job or {}).get("kind") != "model":
        return False
    runner = resolve_runner(str((job or {}).get("runner") or ""))
    resume_hook = getattr(runner, "can_resume", None)
    if callable(resume_hook):
        return bool(resume_hook(core, archive, job, execution_status))
    return False


def resolve_host_path(
    runtime: Path,
    raw_value: str | Path | None,
    *,
    must_exist: bool = False,
    expect_dir: bool | None = None,
) -> Path | None:
    """Resolve a host filesystem path cleanly while rejecting control characters."""
    if raw_value is None:
        return None
    text = str(raw_value).strip()
    if not text or any(ch in text for ch in ("\n", "\r", "\0")):
        return None
    candidate = Path(text).expanduser()
    try:
        resolved = candidate.resolve() if candidate.is_absolute() else (runtime / candidate).resolve()
    except (ValueError, OSError):
        return None
    if must_exist and not resolved.exists():
        return None
    if expect_dir is True and not resolved.is_dir():
        return None
    if expect_dir is False and not resolved.is_file():
        return None
    return resolved


def probe_python_modules(
    python_executable: str,
    modules: Sequence[str],
    *,
    timeout: float = 10.0,
) -> dict[str, bool]:
    """Probe whether Python modules are importable in an isolated interpreter subprocess."""
    names = [str(name).strip() for name in modules if str(name).strip()]
    results = {name: False for name in names}
    if not python_executable or not names:
        return results
    script = (
        "import importlib.util, json, sys; "
        "names = json.loads(sys.argv[1]); "
        "print(json.dumps({n: importlib.util.find_spec(n) is not None for n in names}))"
    )
    try:
        completed = subprocess.run(
            [python_executable, "-c", script, json.dumps(names)],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return results
    if completed.returncode != 0:
        return results
    try:
        parsed = json.loads((completed.stdout or "").strip() or "{}")
    except ValueError:
        return results
    if not isinstance(parsed, dict):
        return results
    return {name: bool(parsed.get(name)) for name in names}


def probe_cuda_devices(*, timeout: float = 10.0) -> dict[str, Any]:
    """Query host NVIDIA GPUs via nvidia-smi without importing CUDA libraries into the Lab process."""
    nvidia_smi = shutil.which("nvidia-smi")
    if not nvidia_smi:
        return {"available": False, "count": 0, "devices": [], "error": "nvidia-smi not found"}
    try:
        completed = subprocess.run(
            [
                nvidia_smi,
                "--query-gpu=index,name,memory.total",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"available": False, "count": 0, "devices": [], "error": str(exc)}
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout or "").strip() or f"exit {completed.returncode}"
        return {"available": False, "count": 0, "devices": [], "error": message}
    devices: list[dict[str, Any]] = []
    for raw_line in (completed.stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = [part.strip() for part in line.split(",")]
        if len(parts) < 3:
            continue
        index_raw, gpu_name, memory_raw = parts[0], parts[1], parts[2]
        try:
            index_val: int | str = int(index_raw)
        except ValueError:
            index_val = index_raw
        try:
            memory_mb: int | str = int(float(memory_raw))
        except ValueError:
            memory_mb = memory_raw
        devices.append({"index": index_val, "name": gpu_name, "memory_total_mb": memory_mb})
    return {"available": bool(devices), "count": len(devices), "devices": devices, "error": None}
