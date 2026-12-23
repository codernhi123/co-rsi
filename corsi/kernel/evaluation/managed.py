# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Execute Target and grading calls under the same process owner as operators."""

import contextlib
import importlib
import os

from corsi.adapters.benchmark.binding import create_instance
from corsi.contracts.benchmark import AdapterError
from corsi.kernel.dispatch.worker import decode
from corsi.substrate.preparation import ScoringContext


def construct(spec):
    cls = importlib.import_module(spec["module"])
    for part in spec["name"].split("."):
        cls = getattr(cls, part)
    if "prepared" in spec:
        prepared = decode(spec["prepared"])
        return create_instance(cls, prepared, ScoringContext(prepared, spec.get("config", {}), **spec["runtime"]))
    if "runtime" in spec:
        instance = cls.from_runtime(spec.get("config", {}), spec["runtime"])
    else:
        instance = cls(**spec.get("config", {}))
    metering = spec.get("metering", getattr(instance, "metering", "none"))
    if metering not in ("gateway", "external", "none"):
        raise ValueError("Invalid metering declaration")
    instance.metering = metering
    return instance


def plan_dispatch_steps(kernel, requests):
    """Optional Benchmark-owned batch assignment; the kernel only schedules waves.

    Plans are journaled before target execution, so recovery never reassigns an
    already-started measurement to a different device or comparison phase.
    """
    import hashlib
    import json

    from corsi.kernel.batching import policy_steps
    from corsi.kernel.dispatch.worker import encode

    cls = importlib.import_module(kernel.benchmark["module"])
    for part in kernel.benchmark["name"].split("."):
        cls = getattr(cls, part)
    enabled = getattr(cls, "batch_dispatch_enabled", None)
    if enabled is None or not enabled(kernel.benchmark.get("config", {})):
        return None
    identity = encode(requests)
    key = "evaluation-dispatch:" + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()

    def validate(value):
        error = "Benchmark dispatch requires one JSON assignment with nonnegative wave/phase per evaluation"
        if not isinstance(value, list) or len(value) != len(requests):
            raise ValueError(error)
        for assignment in value:
            if not isinstance(assignment, dict):
                raise ValueError(error)
            if any(type(assignment.get(key)) is not int or assignment[key] < 0 for key in ("wave", "phase")):
                raise ValueError(error)

    return (yield from policy_steps(kernel, key, kernel.benchmark, "plan_evaluations", [requests], validate))


def plan_dispatch(kernel, requests):
    with contextlib.closing(plan_dispatch_steps(kernel, requests)) as steps:
        try:
            request = next(steps)
            steps.send(kernel.executor.execute(*request.args, **request.kwargs))
        except StopIteration as completed:
            return completed.value
    raise RuntimeError("Dispatch policy yielded more than one execution")


def evaluation_waves(requests, assignments):
    """Yield indexed evaluation requests in Benchmark dispatch order."""
    rows = [{key: value for key, value in request.items() if key != "dispatch_group"} for request in requests]
    if assignments is None:
        yield list(enumerate(rows))
        return
    groups = {}
    for index, (row, hint) in enumerate(zip(rows, assignments, strict=True)):
        row["evaluation_dispatch"] = hint
        groups.setdefault((hint["wave"], hint["phase"]), []).append((index, row))
    for _, group in sorted(groups.items()):
        yield group


def recipe_bindings(config, prepared, directory, run_id, root_id):
    public = dict(
        directory=str(directory),
        run_id=run_id,
        root_id=root_id,
        public_artifacts=prepared["public_artifacts"],
        conditions=prepared["conditions"]["execution"],
        evaluation_conditions={
            key: prepared["conditions"][key] for key in ("grader_id", "runtime_id", "metrics")
        },
    )
    private = dict(directory=str(directory), run_id=run_id, root_id=root_id)
    return (
        dict(config["target"]["adapter"], runtime=public),
        dict(config["evaluation"]["benchmark"], prepared=prepared, runtime=private),
    )


def _extract_target_model_endpoint(target, spec):
    cfg = spec.get("config") or {}
    if not isinstance(cfg, dict):
        cfg = {}
    target_cfg = getattr(target, "config", None)
    merged = dict(cfg, **target_cfg) if isinstance(target_cfg, dict) and target_cfg else cfg
    nested_model = merged.get("model")
    if isinstance(nested_model, dict):
        client = nested_model.get("client")
        client_cfg = (client.get("config") if isinstance(client, dict) else None) or {}
        provider = nested_model.get("provider") or client_cfg.get("provider") or client_cfg.get("client_provider")
        api_base = client_cfg.get("api_base") or client_cfg.get("base_url")
    else:
        provider = getattr(target, "usage_provider", None) or merged.get("provider") or merged.get("client_provider")
        api_base = (
            getattr(target, "api_base", None)
            or getattr(target, "base_url", None)
            or merged.get("api_base")
            or merged.get("base_url")
        )
        if not api_base and merged.get("base_url_env"):
            api_base = os.environ.get(merged["base_url_env"]) or merged["base_url_env"]
        if not api_base and merged.get("container_image"):
            api_base = "http://model-egress:8080/v1"
    if not provider and not api_base:
        return None
    return (str(provider or "default"), str(api_base or "default"), "target")


class ManagedEvaluation:
    # ProcessExecutor enforces the persisted execution deadline and confirms exit.
    enforces_timeout = True
    _bound_session_spec = None

    def __init__(self, executor, target, benchmark, cancelled=lambda: False):
        self.last_execution = None
        self.cancelled = cancelled
        self.executor, self.target_spec, self.benchmark_spec = executor, target, benchmark
        self.target, self.benchmark = construct(target), construct(benchmark)

    @contextlib.contextmanager
    def bind_snapshot(self, snapshot_id: str, split: str):
        binder = getattr(self.target, "bind_snapshot", None)
        # Cancelled recovery only reads receipts for previously started episodes.
        if self.cancelled() or not callable(binder):
            yield
            return
        with binder(snapshot_id, split) as session_info:
            if isinstance(session_info, dict) and session_info:
                patched = dict(self.target_spec)
                patched["runtime"] = dict(
                    self.target_spec.get("runtime") or {},
                    bound_session=session_info,
                )
                self._bound_session_spec = patched
            try:
                yield session_info
            finally:
                self._bound_session_spec = None

    def _value(self, result):
        self.last_execution = result.get("execution") if result is not None else None
        if result is None:
            raise AdapterError("Launch was not confirmed before interruption", retryable=True)
        if result["status"] != "completed":
            bounded_timeout = (
                getattr(self.target, "allow_failure_scores", False)
                and (result.get("execution") or {}).get("termination_reason") == "timeout"
            )
            facts = dict(result.get("facts") or {})
            for imported in result.get("sandbox_artifacts", ()):
                refs = facts.setdefault("artifacts", [])
                refs.extend(ref for ref in imported["references"] if ref not in refs)
                if "execution_artifacts" not in facts or not imported["manifest"]["complete"]:
                    facts["execution_artifacts"] = imported["manifest"]
            audits = result.get("sandbox_audits") or []
            broker_interrupted = False
            if audits:
                from corsi.substrate.sandbox.audit import aggregate_usage

                # Failed business execution does not erase a completed model bill.
                component = self.benchmark if (self.last_execution or {}).get("method") == "grade" else self.target
                facts["token_usage"] = aggregate_usage(
                    audits,
                    provider=getattr(component, "usage_provider", ""),
                    model=getattr(component, "usage_model", ""),
                )
                facts["sandbox_audits"] = audits
                broker_interrupted = (
                    result.get("failure_kind") == "ConnectionRefusedError"
                    and (self.last_execution or {}).get("method") in ("execute", "execute_with_recovery")
                    and facts["token_usage"]["complete"]
                    and all(not (scope.get("audit") or {}).get("violations") for scope in audits)
                )
            for key in ("http_status", "rate_limited", "failure_kind"):
                if key in result and key not in facts:
                    facts[key] = result[key]
            raise AdapterError(
                result.get("reason", "execution failed"),
                retryable=result.get("retryable", False) or bounded_timeout or broker_interrupted,
                fatal=result.get("fatal", False),
                cancelled=result.get("cancelled", False),
                wait=result.get("wait", 0),
                facts=facts,
            )
        return decode(result["value"])

    def recover(self, execution_id):
        return self._value(self.executor.recover(execution_id))

    def run(
        self,
        stage,
        task,
        output,
        snapshot_id,
        timeout,
        execution_id,
        *,
        deadline=None,
        previous_failures=None,
    ):
        args = [snapshot_id, task] if stage == "execute" else [task, output]
        active_target_spec = self._bound_session_spec or self.target_spec
        spec = active_target_spec if stage == "execute" else self.benchmark_spec
        return self._value(
            self.executor.execute(
                execution_id,
                spec,
                ("execute_with_recovery" if previous_failures is not None else "execute")
                if stage == "execute"
                else "grade",
                args,
                timeout=timeout,
                deadline=deadline,
                kwargs=dict(
                    timeout=timeout,
                    **({"previous_failures": previous_failures} if previous_failures is not None else {}),
                ),
                cancelled=self.cancelled,
            )
        )

    def iterate(
        self,
        stage,
        task,
        output,
        snapshot_id,
        timeout,
        execution_id,
        *,
        deadline=None,
        previous_failures=None,
        cancelled=lambda: False,
    ):
        """Yield execution to the single-writer coordinator, without worker threads."""
        from corsi.kernel.scheduling import ExecutionRequest

        args = [snapshot_id, task] if stage == "execute" else [task, output]
        active_target_spec = self._bound_session_spec or self.target_spec
        spec = active_target_spec if stage == "execute" else self.benchmark_spec
        req_kwargs = dict(
            timeout=timeout,
            deadline=deadline,
            kwargs=dict(
                timeout=timeout,
                **({"previous_failures": previous_failures} if previous_failures is not None else {}),
            ),
            cancelled=lambda: self.cancelled() or cancelled(),
        )
        if stage == "execute":
            model_endpoint = _extract_target_model_endpoint(self.target, spec)
            if model_endpoint is not None:
                req_kwargs["model_endpoint"] = model_endpoint
        result = yield ExecutionRequest(
            (
                execution_id,
                spec,
                ("execute_with_recovery" if previous_failures is not None else "execute")
                if stage == "execute"
                else "grade",
                args,
            ),
            req_kwargs,
        )
        return self._value(result)
