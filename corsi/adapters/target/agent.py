# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Native Target: the complete managed Harness execution and usage flow."""

import asyncio
import os
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.shared.backends import create_target
from corsi.adapters.shared.task_workspace import (
    EXECUTION_CONTEXT,
    PATCH_RESULT,
    WORKSPACE_CONTEXT,
    validate_workspace_harness,
)
from corsi.adapters.shared.task_workspace import (
    LEGACY_WORKSPACE as LEGACY_WORKSPACE,
)
from corsi.adapters.target.base import Target
from corsi.contracts.benchmark import AdapterError, execution_spec, validate_execution_input
from corsi.harness.harness_options import native_llm, native_options, normalize_native_target
from corsi.substrate.configuration import number, text
from corsi.substrate.metering.external_usage import collect_usage, usage_is_complete
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from corsi.substrate.telemetry.log_redaction import redact


class _TaskArtifacts:
    """Publish outputs without replaying the execution journal.

    The Runner validates references against the main run when recording results.
    """

    def __init__(self, directory, run_id):
        self.archive = Archive(Path(directory) / "agent-outputs", run_id)

    def write_json_artifact(self, relative, content):
        prefix = "agent-outputs/"
        if not relative.startswith(prefix):
            raise ValueError("Task artifacts must stay in agent-outputs")
        reference = self.archive.write_json_artifact(relative.removeprefix(prefix), content)
        return dict(reference, path=prefix + reference["path"])

    def write_patch(self, name, data):
        reference = self.archive.write_artifact(f"{name}.patch", data)
        return dict(reference, path=f"agent-outputs/{reference['path']}")


class LocalTarget(Target):
    metering = "external"
    execution_timeout = 120
    retry_safe = False
    requires_usage = True

    @property
    def allow_failure_scores(self):
        return self.config["failure_policy"] == "score"

    @property
    def score_on_model_call_budget(self):
        return self.config.get("score_on_model_call_budget") is True

    @property
    def score_on_execution_timeout(self):
        return self.config.get("score_on_execution_timeout") is True

    @property
    def usage_metric(self):
        return "tokens" if self.allow_failure_scores else None

    @property
    def usage_provider(self):
        return self.config["provider"]

    @property
    def usage_model(self):
        return os.environ.get(self.config["model_env"], "")

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        value = normalize_native_target(config, base_dir)
        if value.get("upstream_stream") and not value.get("trusted_model_gateway"):
            raise ValueError("Target upstream streaming requires the trusted gateway")
        return value

    @classmethod
    def validate_execution_spec(cls, config, spec):
        if "workspace" not in spec:
            return
        kind = spec["workspace"].get("kind")
        if kind == "git":
            from corsi.harness.registry import harness

            validate_workspace_harness(harness(config.get("backend", "liteagent")))
            if not config.get("container_image"):
                raise ValueError("Git workspace execution requires a Broker Task image")
            return
        if kind == "interactive_env":
            from corsi.contracts.environment import InteractiveEnvironment
            from corsi.harness.registry import harness, resolve

            backend = config.get("backend", "liteagent")
            selected = harness(backend)
            if "interactive_env" not in selected.task_kinds:
                raise ValueError(f"Harness {backend!r} does not support interactive_env execution")
            if config.get("container_image"):
                raise ValueError("interactive_env currently requires host execution")
            provider = resolve(spec["workspace"]["provider"])
            if not isinstance(provider, type) or not issubclass(provider, InteractiveEnvironment):
                raise ValueError("interactive_env provider must subclass InteractiveEnvironment")
            return
        raise ValueError(f"LocalTarget does not support workspace kind: {kind!r}")

    @classmethod
    def from_runtime(cls, config, runtime):
        target = cls(runtime["directory"], runtime["run_id"], config)
        conditions = runtime.get("conditions", {})
        cls.validate_execution_spec(target.config, execution_spec(conditions))
        target.execution.update(conditions)
        return target

    def __init__(self, directory, run_id, config):
        self.directory, self.run_id = Path(directory), run_id
        self.config = self.normalize_config(config, base_dir=None)
        self.execution_timeout = self.config["timeout"]
        self.execution = {}

    def execute(self, snapshot_id, task, *, timeout):
        return self.execute_with_recovery(snapshot_id, task, timeout=timeout, previous_failures=[])

    def execute_with_recovery(self, snapshot_id, task, *, timeout, previous_failures):
        number(timeout, "timeout")
        prompt = text(task.public_input.get("prompt"), "prompt")
        # Credentials are read only in the execution process, never serialized.
        llm = self._model_config()
        cap = self.config["max_retry_tokens"] or self.config["max_tokens"]
        for failure in previous_failures:
            prior = failure.get("output", {})
            requested = prior.get("request_max_tokens", llm["max_tokens"])
            if type(requested) is int and requested > 0:
                llm["max_tokens"] = min(
                    cap,
                    max(
                        llm["max_tokens"],
                        requested * (2 if prior.get("failure_kind") == "output_limit" else 1),
                    ),
                )
        store = SnapshotStore(self.directory, FileRules(lambda _: True, "agent-snapshot"), create=False)
        snapshot = store.load(snapshot_id)
        archive = _TaskArtifacts(self.directory, self.run_id)
        adapter = self._adapter(llm, timeout)
        return self._execute(adapter, store, snapshot, archive, task, prompt, llm, previous_failures)

    def _model_config(self):
        return native_llm(self.config)

    def _adapter(self, llm, timeout):
        options = native_options(self.config)
        from corsi.harness.registry import harness as resolve_harness

        task_options = resolve_harness(self.config["backend"]).task_options
        options.update({key: self.config[key] for key in task_options if key in self.config})
        if self.config["backend"] == "liteagent" and not self.config.get("container_image"):
            from corsi.adapters.target.harness.liteagent import web_options

            options["web"] = web_options(self.config)
        options["timeout"] = min(timeout, self.execution_timeout)
        adapter = create_target(llm, self.config["backend"], **options)
        from corsi.substrate.sandbox.options import broker_options

        adapter.broker_options = broker_options(self.config)
        return adapter

    def validate_candidate(self, files):
        from corsi.harness.registry import harness, resolve
        check = harness(self.config["backend"]).candidate_check
        if check:
            resolve(check)(files, self.config)

    @staticmethod
    def allows_incomplete_usage(evidence):
        return evidence.get("recovered_gateway_timeout") is True or evidence.get("recovered_gateway_rate_limit") is True

    def _recovered_gateway_rate_limit(self, trace, usage):
        from corsi.substrate.sandbox.audit import verified_rate_limit_recovery

        return self.config["backend"] in {"jiuwenswarm", "jiuwenswarm-source"} and verified_rate_limit_recovery(
            trace, asdict(usage)
        )

    def _recovered_gateway_timeout(self, answer, trace, usage):
        if self.config["backend"] != "liteagent" or not answer.strip():
            return False
        audit = next((row for row in trace if row.get("type") == "trusted_model_gateway"), None)
        if audit is None or audit["violations"]:
            return False
        records = audit["records"]
        if not records or records[-1].get("error"):
            return False
        successful = [row for row in records if not row.get("error")]
        timeouts = len(records) - len(successful)
        return (
            0 < len(successful) <= self.config["max_turns"]
            and 0 < usage.missing_usage_calls <= timeouts
            and all(
                row.get("retryable_timeout") is True and row.get("error_kind") == "timeout"
                for row in records
                if row.get("error")
            )
            and usage_is_complete(collect_usage(successful))
        )

    def _task_context(self, task, snapshot_id):
        return dict(
            run_id=self.run_id,
            task_id=task.task_id,
            execution_id=os.environ.get("CORSI_EXECUTION_ID"),
            deadline=float(os.environ.get("CORSI_EXECUTION_DEADLINE", "inf")),
            **({"artifact_directory": str(self.directory)} if "execution_artifacts" in self.config else {}),
        )

    async def _run_interactive(self, adapter, resources, prompt, working, context, task, snapshot_id, spec, workspace):
        from corsi.adapters.benchmark.pinned_data import digest
        from corsi.harness.registry import resolve
        from corsi.substrate.metering.external_usage import UsageStats
        from corsi.substrate.process.supervision import ExecutionUncertain
        from corsi.substrate.storage._archive_storage import read_regular

        env_cls = resolve(spec["workspace"]["provider"])
        env = env_cls.from_execution(
            spec["workspace"].get("config", {}),
            directory=self.directory,
            run_id=self.run_id,
        )
        deadline = min(time.time() + min(adapter.timeout, self.execution_timeout), context["deadline"])
        result = ("", [], UsageStats(), None)
        cancelled = None
        env_artifact = None
        runtime_token = None
        try:
            try:
                handle = await env.start(
                    task,
                    workspace,
                    snapshot_id=snapshot_id,
                    working_dir=Path(working),
                    deadline=deadline,
                )
            except ExecutionUncertain:
                raise
            except asyncio.CancelledError as exc:
                cancelled = exc
                raise
            except Exception as exc:
                return ("", [], UsageStats(), env.classify_infrastructure_error(exc)), None, None, None
            endpoint = handle.endpoint.to_dict()
            runtime_token = endpoint["token"]
            effective_prompt = f"{prompt}\n\n{handle.prompt_addon}" if handle.prompt_addon else prompt
            run_ctx = dict(
                context,
                deadline=deadline,
                runtime_tools=endpoint,
                allow_no_final_text=True,
            )
            try:
                result = await adapter.arun_task(resources, effective_prompt, working, ctx=run_ctx)
            except asyncio.CancelledError as exc:
                cancelled = exc
                result = getattr(exc, "target_result", None)
                if result is None:
                    raise
            answer, trace, usage, error = result
            if cancelled is None and error is None:
                try:
                    env_artifact = await env.finish(
                        task,
                        snapshot_id=snapshot_id,
                        archive_dir=self.directory,
                        deadline=deadline,
                    )
                    if not isinstance(env_artifact, dict):
                        raise ValueError("Environment finish did not return an ArtifactRef")
                    art_path = env_artifact.get("path")
                    art_sha = env_artifact.get("sha256")
                    if not isinstance(art_path, str) or not isinstance(art_sha, str):
                        raise ValueError("Environment finish ArtifactRef requires path and sha256")
                    if digest(read_regular(self.directory, art_path)) != art_sha:
                        raise ValueError("Interactive environment artifact digest mismatch")
                except ExecutionUncertain:
                    raise
                except Exception as exc:
                    result = (answer, trace, usage, env.classify_infrastructure_error(exc))
                    env_artifact = None
        finally:
            await env.close()
        return result, cancelled, env_artifact, runtime_token

    def _execute(self, adapter, store, snapshot, archive, task, prompt, llm, previous_failures):
        snapshot_id = snapshot.snapshot_id
        started = time.monotonic()
        cancelled = None
        patch_artifact = None
        env_artifact = None
        extra_secrets = []
        with (
            store.materialize(snapshot) as resources,
            TemporaryDirectory(prefix="corsi-agent-task-") as working,
        ):
            context = self._task_context(task, snapshot_id)
            spec = execution_spec(getattr(self, "execution", {}))
            workspace = validate_execution_input(spec, getattr(task, "execution_input", None))
            env_mode = workspace is not None and spec["workspace"]["kind"] == "interactive_env"
            if workspace is not None and not env_mode:
                context[EXECUTION_CONTEXT] = spec
                context[WORKSPACE_CONTEXT] = workspace
            collect_patch = workspace is not None and spec["result"]["kind"] == "git_patch"
            if env_mode:
                result, cancelled, env_artifact, runtime_token = asyncio.run(
                    self._run_interactive(
                        adapter, resources, prompt, working, context, task, snapshot_id, spec, workspace
                    )
                )
                if runtime_token:
                    extra_secrets.append(runtime_token)
            else:
                try:
                    result = adapter.run_task(
                        resources,
                        prompt,
                        working,
                        ctx=context,
                    )
                except asyncio.CancelledError as exc:
                    cancelled = exc
                    result = getattr(exc, "target_result", None)
                    if result is None:
                        raise
            answer, trace, usage, error = result
            complete = cancelled is None and usage_is_complete(usage)
            patch = context.get(PATCH_RESULT)
            patch_text = None
            if collect_patch:
                if isinstance(patch, bytes):
                    try:
                        patch_text = patch.decode("utf-8")
                    except UnicodeDecodeError:
                        patch_text = None
                elif error is None:
                    error = "Target did not return the declared Git patch"
            kind = self._failure_kind(error, trace, workspace=None if env_mode else workspace, usage_complete=complete)
            evidence = redact(
                dict(
                    snapshot_id=snapshot_id,
                    task_id=task.task_id,
                    content_id=task.content_id,
                    repetition=task.repetition,
                    task_prompt=prompt,
                    answer=answer,
                    trace=trace,
                    usage=asdict(usage),
                    external_usage_complete=complete,
                    error=error,
                    failure_kind=kind,
                    request_max_tokens=llm["max_tokens"],
                    **({"model_patch": patch_text} if collect_patch and patch_text is not None else {}),
                ),
                [llm["api_key"], llm["base_url"], *extra_secrets],
            )
            if cancelled is None and not error and not complete:
                if self._recovered_gateway_timeout(answer, trace, usage):
                    evidence["recovered_gateway_timeout"] = True
                elif self._recovered_gateway_rate_limit(trace, usage):
                    evidence["recovered_gateway_rate_limit"] = True
            output_id = uuid.uuid4().hex
            artifact = archive.write_json_artifact(f"agent-outputs/{output_id}.json", evidence)
            patch_ready = complete or evidence.get("recovered_gateway_rate_limit")
            if collect_patch and error is None and patch_ready:
                patch_artifact = archive.write_patch(output_id, patch)
        missing_required_usage = self.requires_usage and not complete and not self.allows_incomplete_usage(evidence)
        from corsi.substrate.sandbox.audit import observed_model, role_totals, role_usage

        requests = [row for row in trace if row.get("type") == "model_usage"]
        roles = role_usage(requests)
        model = llm["model_name"]
        if any("model" in row for row in roles.values()):
            model = observed_model(requests, model)
        execution_artifacts = next(
            (
                row["execution_artifacts"]
                for row in trace
                if row.get("type") == "task_container" and "execution_artifacts" in row
            ),
            {},
        )
        facts = dict(
            status="completed" if not error and not missing_required_usage else "failed",
            output=evidence,
            artifacts=[artifact, *execution_artifacts.get("references", ())],
            **({"execution_artifacts": execution_artifacts["manifest"]} if execution_artifacts else {}),
            elapsed=time.monotonic() - started,
            token_usage=dict(
                provider=self.config["provider"],
                model=model,
                complete=complete,
                usage=role_totals(roles)
                if roles
                else dict(input_tokens=usage.prompt_tokens, output_tokens=usage.completion_tokens),
                granularity="aggregate",
                call_count=usage.llm_calls,
                **({"role_usage": roles} if roles else {}),
            ),
        )
        if patch_artifact is not None:
            facts["artifacts"].append(patch_artifact)
            facts["result_artifacts"] = {"git_patch": patch_artifact}
        elif env_artifact is not None:
            facts["artifacts"].append(env_artifact)
            facts["result_artifacts"] = {spec["result"]["artifact_name"]: env_artifact}
        if cancelled is not None:
            raise AdapterError(
                "Agent cancelled; external usage incomplete",
                fatal=True,
                cancelled=True,
                facts=facts,
            ) from cancelled
        if error or missing_required_usage:
            if (
                self.score_on_model_call_budget
                and kind == "model_call_budget"
                and _settled_model_call_budget(trace, complete)
            ):
                facts["task_failure_kind"] = "model_call_budget"
                raise AdapterError(error, facts=facts)
            # Target completeness is independent of the metering source.
            last_model_call = requests[-1] if requests else {}
            last_status = last_model_call.get("status_code")
            last_error_type = last_model_call.get("error_type")
            is_rate_limit = last_status == 429 or last_error_type == "RateLimitError"
            if is_rate_limit:
                facts["http_status"] = 429
                facts["rate_limited"] = True
            elif isinstance(last_status, int) and last_status in (408, 425, 500, 502, 503, 504):
                facts["http_status"] = last_status
            ordinary = self.allow_failure_scores and kind not in ("configuration", "evidence_incomplete")
            settled_transport = (
                workspace is not None
                and kind == "transient"
                and any(row.get("type") == "task_container" and row.get("removed") is True for row in trace)
            )
            retryable = (
                settled_transport
                or ordinary
                and (
                    kind in ("transient", "model_request_timeout")
                    or (
                        kind == "output_limit"
                        and llm["max_tokens"] < (self.config["max_retry_tokens"] or self.config["max_tokens"])
                    )
                )
            )
            wait = 0
            if settled_transport:
                # Give the route time to recover before spending another clean
                # execution slot. The evaluator persists and bounds this wait.
                transient_failures = sum(
                    (failure.get("output") or {}).get("failure_kind") == "transient" for failure in previous_failures
                )
                wait = (15, 45, 120)[min(transient_failures, 2)]
            if self._scoreable_execution_timeout(error, trace, usage, context):
                facts["task_failure_kind"] = "execution_timeout"
                raise AdapterError(error, retryable=True, wait=wait, facts=facts)
            err = AdapterError(
                error or "Agent external usage incomplete",
                fatal=not (ordinary or settled_transport),
                retryable=retryable,
                wait=wait,
                facts=facts,
            )
            if is_rate_limit:
                err.status_code = 429
                err.http_status = 429
                err.rate_limited = True
            elif isinstance(last_status, int) and last_status in (408, 425, 500, 502, 503, 504):
                err.status_code = last_status
                err.http_status = last_status
            raise err
        invalid_answer = "Agent answer or token counters are invalid"
        if not isinstance(answer, str):
            raise AdapterError(invalid_answer, fatal=True, facts=facts)
        token_counts = (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens)
        if (
            any(type(value) is not int or value < 0 for value in token_counts)
            or usage.total_tokens != usage.prompt_tokens + usage.completion_tokens
        ):
            raise AdapterError(invalid_answer, fatal=True, facts=facts)
        # Repository patch and interactive env tasks grade structured artifacts.
        if not collect_patch and not env_mode:
            facts["answer"] = evidence["answer"]
        return facts

    def _scoreable_execution_timeout(self, error, trace, usage, context):
        if not self.score_on_execution_timeout:
            return False
        from corsi.harness.registry import harness, resolve

        callback = harness(self.config["backend"]).scoreable_execution_timeout
        if callback is None:
            return False
        return resolve(callback)(
            error, trace, usage, run_id=self.run_id, execution_id=context.get("execution_id")
        )

    def _failure_kind(self, error, trace, *, workspace, usage_complete):
        if error and error.startswith("EnvironmentInfrastructureError:"):
            return "configuration"
        if not error or workspace is None:
            return classify_failure(error, trace, model_request_timeout=self.config.get("model_request_timeout"))
        from corsi.harness.registry import harness, resolve
        selected = harness(self.config["backend"])
        interrupted = resolve(selected.workspace_round_interrupted) if selected.workspace_round_interrupted else None
        kind = classify_failure(error, trace, scoreable_workspace=True, workspace_round_interrupted=interrupted)
        if selected.workspace_retry and resolve(selected.workspace_retry)(error, trace, usage_complete=usage_complete):
            return "transient"
        return kind


def _settled_model_call_budget(trace, usage_complete):
    if not usage_complete:
        return False
    containers = [row for row in trace if row.get("type") == "task_container"]
    gateways = [row for row in trace if row.get("type") == "trusted_model_gateway"]
    if len(containers) != 1 or len(gateways) != 1:
        return False
    container, audit = containers[0], gateways[0]
    if (
        container.get("removed") is not True
        or container.get("timed_out") is not False
        or container.get("exit_code") != 0
    ):
        return False
    artifacts = container.get("execution_artifacts")
    if container.get("failure_kind") or (artifacts and artifacts["manifest"]["complete"] is not True):
        return False
    if audit.get("budget_exhausted") is not True or audit.get("role_budget_rejections"):
        return False
    records = audit.get("records")
    limit = audit.get("max_calls")
    if type(limit) is not int or not isinstance(records, list) or not 0 < limit == len(records):
        return False
    # Older Chat gateways use this same rejection for malformed requests. A
    # full, settled audit and its quota flag establish the quota cause.
    violations = audit.get("violations")
    if not (
        violations == ["Invalid request or trusted model budget exhausted"]
        or (violations == [] and audit.get("task_budget_rejections"))
    ):
        return False
    return all(
        isinstance(row, dict) and row.get("status_code") == 200 and row.get("finish_reason") and not row.get("error")
        for row in records
    ) and usage_is_complete(collect_usage(records))


def classify_failure(
    error, trace, *, scoreable_workspace=False, workspace_round_interrupted=None, model_request_timeout=None
):
    if not error:
        return None
    if error.startswith("TaskContainerTimeout:"):
        return "execution"
    if any(
        row.get("type") == "trusted_model_gateway"
        and "Messages request violated gateway policy" in row.get("violations", ())
        for row in trace
    ):
        return "execution"
    if any(row.get("budget_exhausted") for row in trace):
        return "model_call_budget"
    for row in trace:
        if row.get("type") == "task_container" and row.get("failure_kind") in (
            "container_oom",
            "execution_timeout",
            "task_exit",
            "evidence_incomplete",
        ):
            return row["failure_kind"]
    calls = [row for row in trace if row.get("type") == "model_usage"]
    last = calls[-1] if calls else {}
    reason = last.get("finish_reason")
    if reason in ("length", "max_output_tokens"):
        return "output_limit"
    if reason == "content_filter" or last.get("error_code") in (
        "content_filter",
        "content_policy_violation",
    ):
        return "filtered"
    status = last.get("status_code")
    if status in (400, 401, 402, 403, 404, 422) or (
        scoreable_workspace and last.get("network_error_type") == "tls_certificate"
    ):
        return "configuration"
    gateway_stage, gateway_kind = last.get("error_stage"), last.get("error_kind")
    interrupted_request = (
        status is None
        and gateway_stage in ("request", "response_headers")
        and gateway_kind in ("timeout", "transport", "http_protocol")
    )
    interrupted_response = (
        status == 200
        and gateway_stage in ("response_body", "response_stream")
        and gateway_kind in ("timeout", "transport", "http_protocol")
    )
    invalid_stream = (
        status == 200 and gateway_stage == "response_stream" and gateway_kind in ("invalid_json", "invalid_response")
    )
    if status == 429 or (isinstance(status, int) and status >= 500):
        return "transient"
    interrupted = interrupted_request or interrupted_response or invalid_stream
    if scoreable_workspace:
        if interrupted or workspace_round_interrupted and workspace_round_interrupted(error, trace, last):
            return "transient"
    request_timeout = last.get("request_policy", {}).get("model_request_timeout", model_request_timeout)
    if gateway_kind == "timeout" and request_timeout is not None:
        return "model_request_timeout"
    if last.get("error_type") in (
        "APITimeoutError",
        "APIConnectionError",
        "RateLimitError",
        "InternalServerError",
        "TimeoutError",
        "CancelledError",
    ):
        return "transient"
    return "execution" if calls else "configuration"


# Preserve historical class imports and derived Harness adapters.
AgentTarget = LocalTarget
