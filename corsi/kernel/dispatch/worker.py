# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Kernel worker process entrypoint and capability-wired ProcessExecutor."""

import dataclasses
import sys
import time
from pathlib import Path

from corsi.contracts import interfaces, models
from corsi.contracts.evaluation import ExecutionUncertain as ExecutionUncertain
from corsi.kernel.component_identity import discard_digest
from corsi.kernel.dispatch.worker_events import collect_worker_events
from corsi.substrate.execution.supervisor import (
    ExecutionFailed as ExecutionFailed,
)
from corsi.substrate.execution.supervisor import (
    ProcessExecutor as _BaseProcessExecutor,
)
from corsi.substrate.execution.supervisor import (
    RecoverableExecutionError as RecoverableExecutionError,
)
from corsi.substrate.execution.supervisor import (
    decode as decode,
)
from corsi.substrate.execution.supervisor import (
    encode as encode,
)
from corsi.substrate.execution.supervisor import (
    format_failure_result,
    prepare_worker_environment,
    run_worker_entrypoint,
)
from corsi.substrate.execution.supervisor import (
    publish as publish,
)
from corsi.substrate.execution.supervisor import (
    read as read,
)
from corsi.substrate.storage._archive_storage import encode_json


def _work(directory):
    directory = Path(directory)
    request = read(directory / "request.json")
    prepare_worker_environment(directory, request)
    spec = request["operator"]
    result = dict(execution_id=request["execution_id"], started_at=time.time())
    initialized = False
    try:
        from corsi.kernel.evaluation.managed import construct

        operator = construct(spec)
        args = decode(request.pop("args"))
        kwargs = decode(request.pop("kwargs", {}))
        if request.get("workspace"):
            from corsi.substrate.storage.scope_guard import ScopeGuard
            from corsi.substrate.storage.snapshot_store import CandidateDirectory

            workspace = request["workspace"]
            policy = workspace.get("policy", {})
            validator = None
            if policy.get("resource_validator"):
                from corsi.harness.registry import resource_validator

                validator = resource_validator(policy["resource_validator"])
            args[0] = CandidateDirectory(
                Path(workspace["path"]),
                workspace["parent_id"],
                ScopeGuard(models.ScopeSpec(**workspace["scope"])),
                max_operations=policy.get("max_operations"),
                resource_validator=validator,
            )
        if args and hasattr(args[-1], "record"):
            from corsi.kernel.dispatch.worker_model import WorkerArtifacts

            args[-1] = dataclasses.replace(args[-1], record=WorkerArtifacts(directory))
        if request.get("model") is not None:
            from corsi.kernel.dispatch.worker_model import build_models

            model, named = build_models(directory, request["model"])
            changes = dict(model=model)
            if named and any(item.name == "models" for item in dataclasses.fields(args[-1])):
                changes["models"] = named
            args[-1] = dataclasses.replace(args[-1], **changes)
        if request.get("probe"):
            from corsi.kernel.evaluation.probe import WorkerProbe

            args[-1] = dataclasses.replace(args[-1], probe=WorkerProbe(directory, request["deadline"]))
        if request.get("history"):
            from corsi.kernel.state.history import WorkerHistory

            field = "history_query" if isinstance(args[-1], interfaces.OptimizeContext) else "history"
            args[-1] = dataclasses.replace(args[-1], **{field: WorkerHistory(directory, request["deadline"])})
        if request.get("trainer") is not None:
            from corsi.kernel.dispatch.worker_model import build_trainer_capabilities

            catalog_view, bound_trainer = build_trainer_capabilities(directory, request["trainer"])
            if hasattr(args[-1], "model_catalog"):
                args[-1] = dataclasses.replace(args[-1], model_catalog=catalog_view)
            if bound_trainer is not None and hasattr(args[-1], "trainer"):
                args[-1] = dataclasses.replace(args[-1], trainer=bound_trainer)
        method = getattr(operator, request["method"])
        initialized = True
        value = method(*args, **kwargs)
        encoded = encode(value)
        if request["method"] == "grade":
            try:
                encode_json(encoded)
            except (ValueError, TypeError) as exc:
                from corsi.contracts.benchmark import AdapterError

                facts = {}
                if isinstance(value, dict) and isinstance(value.get("token_usage"), dict):
                    try:
                        encode_json(value["token_usage"])
                    except (ValueError, TypeError):
                        pass
                    else:
                        facts["token_usage"] = value["token_usage"]
                raise AdapterError(f"Invalid grade result: {exc}", facts=facts) from exc
        result.update(status="completed", value=encoded)
    except Exception as exc:
        failure = format_failure_result(request["execution_id"], result["started_at"], exc, initialized=initialized)
        result.update(failure)
    result["ended_at"] = time.time()
    publish(directory / "result.json", result)


def _normalize_saved_request(saved):
    # Old execution requests may carry implementation digests. All dispatch
    # inputs, including workspace and model settings, still have to match.
    discard_digest(saved.get("operator"))
    discard_digest((saved.get("model") or {}).get("client"))


class ProcessExecutor(_BaseProcessExecutor):
    """Kernel-configured ProcessExecutor supplying worker capability wiring and event collection."""

    default_worker_module = __name__

    def __init__(
        self,
        directory,
        *,
        events=None,
        worker_module=None,
        observation_collector=None,
        request_normalizer=None,
    ):
        super().__init__(
            directory,
            events=events,
            worker_module=worker_module,
            observation_collector=collect_worker_events if observation_collector is None else observation_collector,
            request_normalizer=_normalize_saved_request if request_normalizer is None else request_normalizer,
        )


if __name__ == "__main__":
    if sys.argv[1] == "worker":
        run_worker_entrypoint(_work)
