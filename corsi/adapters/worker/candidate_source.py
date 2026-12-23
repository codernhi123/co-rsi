# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Container entrypoint for unpacking and running dynamic candidate Workers."""

import asyncio
import importlib.util
import inspect
import json
import os
import sys
from contextlib import redirect_stdout
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.shared.task_entry import prepare_task, read_request
from corsi.contracts.models import validate_relative_path
from corsi.harness.source_artifact import unpack_artifact
from corsi.substrate.json_io import load_json_strict, write_json_record
from corsi.substrate.metering.external_usage import UsageStats

_DEFAULT_ARTIFACTS_PATH = "/opt/candidate-worker.tar.gz"
_DEFAULT_ENTRIES = ("meta_agent.py", "coding_agent.py")
_CALLABLE_NAMES = ("run_candidate_worker", "run", "main", "edit", "forward")
_CLASS_NAMES = ("MetaAgent", "AgenticSystem", "CandidateWorker")


def _resolve_entrypoint(runtime_dir: Path, entry_spec: str | None) -> tuple[Path, str | None]:
    root = runtime_dir.resolve()
    if entry_spec is None:
        for candidate in _DEFAULT_ENTRIES:
            path = (root / candidate).resolve()
            if path.is_relative_to(root) and path.is_file() and not path.is_symlink():
                return path, None
        raise ValueError("Candidate worker entrypoint (meta_agent.py or coding_agent.py) not found")

    if not isinstance(entry_spec, str) or not entry_spec:
        raise ValueError("Invalid candidate worker entrypoint")
    if ":" in entry_spec:
        rel, fn_name = entry_spec.split(":", 1)
        if not fn_name:
            raise ValueError(f"Invalid candidate worker callable: {entry_spec}")
    else:
        rel, fn_name = entry_spec, None

    if not rel.endswith(".py") and "." in rel:
        rel = rel.replace(".", "/") + ".py"
    validate_relative_path(rel)
    path = (root / rel).resolve()
    if not path.is_relative_to(root) or path.is_symlink() or not path.is_file():
        raise ValueError(f"Candidate worker entrypoint not found: {entry_spec}")
    return path, fn_name


def _load_module(entry_path: Path, runtime_dir: Path):
    module_name = "_corsi_candidate_worker"
    spec = importlib.util.spec_from_file_location(module_name, entry_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load candidate worker module from {entry_path}")
    module = importlib.util.module_from_spec(spec)
    sys_path_added = str(runtime_dir) not in sys.path
    if sys_path_added:
        sys.path.append(str(runtime_dir))
    previous = sys.modules.get(module_name)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        if previous is not None:
            sys.modules[module_name] = previous
        else:
            sys.modules.pop(module_name, None)
        raise
    return module, sys_path_added


def _select_callable(module, fn_name: str | None, context_values: dict):
    if fn_name is not None:
        fn = getattr(module, fn_name, None)
        if not callable(fn):
            raise ValueError(f"Candidate worker callable not found: {fn_name}")
        return fn
    for name in _CALLABLE_NAMES:
        fn = getattr(module, name, None)
        if callable(fn):
            return fn
    for cls_name in _CLASS_NAMES:
        cls = getattr(module, cls_name, None)
        if isinstance(cls, type) and callable(getattr(cls, "forward", None)):
            init_sig = inspect.signature(cls.__init__)
            init_kwargs = {
                name: context_values[name]
                for name in init_sig.parameters
                if name != "self" and name in context_values
            }
            return cls(**init_kwargs).forward
    raise ValueError("Candidate worker module has no runnable entrypoint")


def _invoke_callable(fn, context_values: dict):
    sig = inspect.signature(fn)
    params = sig.parameters
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()):
        kwargs = {
            "workspace": context_values["workspace"],
            "instruction": context_values["instruction"],
            "llm_config": context_values["llm_config"],
            "options": context_values["options"],
        }
        result = fn(**kwargs)
    else:
        positional = []
        kwargs = {}
        for name, param in params.items():
            if param.kind == inspect.Parameter.VAR_POSITIONAL:
                continue
            if name in context_values:
                if param.kind == inspect.Parameter.POSITIONAL_ONLY:
                    positional.append(context_values[name])
                else:
                    kwargs[name] = context_values[name]
            elif param.default is inspect.Parameter.empty:
                raise TypeError(f"Unsupported required parameter {name!r} on candidate worker")
        result = fn(*positional, **kwargs)
    if inspect.isawaitable(result):
        return asyncio.run(result)
    return result


def _normalize_result(outcome) -> dict:
    if isinstance(outcome, dict):
        return dict(
            output=str(outcome.get("output", "")),
            steps=list(outcome.get("steps", [])),
            usage=outcome.get("usage") or asdict(UsageStats()),
            error=outcome.get("error"),
        )
    return dict(
        output="" if outcome is None else str(outcome),
        steps=[],
        usage=asdict(UsageStats()),
        error=None,
    )


def run_candidate_worker(*, artifact_path: str | Path | None = None, export_root: str | Path | None = None) -> dict:
    """Read CORSI_TASK_REQUEST, unpack candidate Worker source, run against workspace, and emit JSON."""
    request_file = Path(os.environ.get("CORSI_TASK_REQUEST", "/tmp/corsi-task-request.json"))
    resolved_export = (
        Path(export_root)
        if export_root is not None
        else Path(os.environ["CORSI_TASK_EXPORT_ROOT"])
        if os.environ.get("CORSI_TASK_EXPORT_ROOT")
        else Path("/tmp/task")
        if Path("/tmp/task").is_dir()
        else request_file.parent
    )
    artifact = Path(artifact_path or os.environ.get("CORSI_CANDIDATE_WORKER_ARTIFACT", _DEFAULT_ARTIFACTS_PATH))

    try:
        payload = read_request(load_json_strict)
        with prepare_task(payload, export_root=resolved_export) as (options, question, _source, working, _, _):
            descriptor = options.get("worker_source_artifact")
            if not descriptor:
                raise ValueError("Missing worker_source_artifact descriptor")
            with TemporaryDirectory(prefix="corsi-candidate-worker-") as tmp_dir:
                runtime_dir = Path(tmp_dir) / "runtime"
                unpack_artifact(descriptor, artifact, runtime_dir)
                for item in runtime_dir.rglob("*"):
                    if item.is_file() and not item.is_symlink():
                        item.chmod(0o444)
                entry_path, fn_name = _resolve_entrypoint(runtime_dir, options.get("worker_entry"))
                llm_config = dict(options.get("config") or {})
                context_values = {
                    "workspace": working,
                    "working": working,
                    "working_dir": working,
                    "repo_path": str(working),
                    "instruction": question,
                    "question": question,
                    "prompt": question,
                    "llm_config": llm_config,
                    "config": llm_config,
                    "options": dict(options),
                    "payload": dict(options),
                }
                with redirect_stdout(sys.stderr):
                    module, added = _load_module(entry_path, runtime_dir)
                    try:
                        fn = _select_callable(module, fn_name, context_values)
                        outcome = _invoke_callable(fn, context_values)
                    finally:
                        sys.modules.pop("_corsi_candidate_worker", None)
                        if added:
                            try:
                                sys.path.remove(str(runtime_dir))
                            except ValueError:
                                pass
                result = _normalize_result(outcome)
                json.dumps(result, allow_nan=False)
    except Exception as exc:
        result = dict(
            output="",
            steps=[],
            usage=asdict(UsageStats(usage_unknown=True)),
            error=f"CandidateWorkerError: {type(exc).__name__}: {exc}",
        )
    try:
        write_json_record(sys.stdout, result, allow_nan=False)
    except (TypeError, ValueError) as exc:
        fallback_result = dict(
            output="",
            steps=[],
            usage=asdict(UsageStats(usage_unknown=True)),
            error=f"CandidateWorkerError: NonSerializableResult: {type(exc).__name__}: {exc}",
        )
        write_json_record(sys.stdout, fallback_result, allow_nan=False)
        return fallback_result
    return result
