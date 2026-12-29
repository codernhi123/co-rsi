# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Kernel worker process entrypoint and capability-wired ProcessExecutor."""

import dataclasses
import sys
import time
from pathlib import Path

from corsi.contracts import models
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
            raw_scope = dict(workspace["scope"])
            guardrail_globs = tuple(
                workspace.get("guardrail_globs")
                if workspace.get("guardrail_globs") is not None
                else raw_scope.pop("guardrail_globs", ())
            )
            raw_scope.pop("guardrail_globs", None)
            args[0] = CandidateDirectory(
                Path(workspace["path"]),
                workspace["parent_id"],
                ScopeGuard(models.ScopeSpec(**raw_scope), guardrail_globs=guardrail_globs),
                max_operations=policy.get("max_operations"),
                resource_validator=validator,
            )
        if args and hasattr(args[-1], "record"):
            from corsi.kernel.dispatch.worker_model import WorkerArtifacts, WorkerReceiptWriter

            ctx_updates = {"record": WorkerArtifacts(directory)}
            if hasattr(args[-1], "save_receipt"):
                ctx_updates["save_receipt"] = WorkerReceiptWriter(directory)
            args[-1] = dataclasses.replace(args[-1], **ctx_updates)
        if request.get("model") is not None:
            from corsi.kernel.dispatch.worker_model import build_models

            client, named = build_models(directory, request["model"])
            updates = {}
            if hasattr(args[-1], "llm"):
                updates["llm"] = client
            if named and hasattr(args[-1], "models"):
                updates["models"] = named
            if hasattr(args[-1], "agent"):
                from corsi.kernel.dispatch.worker_model import AgentClientAdapter

                protocol = getattr(client, "usage_protocol", None)
                if protocol is None and hasattr(client, "client"):
                    protocol = getattr(client.client, "usage_protocol", None)
                if callable(getattr(client, "run", None)) and callable(getattr(client, "edit", None)):
                    updates["agent"] = client
                elif protocol == "corsi.external-agent.v1" and callable(getattr(client, "invoke", None)):
                    updates["agent"] = AgentClientAdapter(client)
            if updates:
                args[-1] = dataclasses.replace(args[-1], **updates)
        has_state_field = bool(args) and dataclasses.is_dataclass(args[-1]) and hasattr(args[-1], "state")
        if request.get("run_state") and has_state_field:
            from corsi.kernel.state.state_service import WorkerStateView

            args[-1] = dataclasses.replace(args[-1], state=WorkerStateView(directory, request["deadline"]))
        if request.get("trainer") is not None:
            from corsi.kernel.dispatch.worker_model import build_trainer_capabilities

            catalog_view, bound_trainer = build_trainer_capabilities(directory, request["trainer"])
            if hasattr(args[-1], "model_catalog"):
                args[-1] = dataclasses.replace(args[-1], model_catalog=catalog_view)
            if bound_trainer is not None and hasattr(args[-1], "trainer"):
                args[-1] = dataclasses.replace(args[-1], trainer=bound_trainer)
        method_name = request["method"]
        from corsi.contracts.interfaces import resolve_operator_method

        method = resolve_operator_method(operator, method_name)
        if method is None:
            raise AttributeError(f"{type(operator).__name__} has no callable {method_name!r}")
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
    # Old execution requests may carry implementation digests or transient
    # workspace pythonpath metadata. All dispatch inputs, including workspace
    # and model settings, still have to match.
    discard_digest(saved.get("operator"))
    discard_digest((saved.get("model") or {}).get("client"))
    saved.pop("pythonpath", None)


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
