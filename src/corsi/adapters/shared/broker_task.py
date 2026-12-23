# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harness payload and transport bridge to the shared Broker protocol."""

import asyncio
import base64
import hashlib
import json
import os
import threading
import time
import uuid
from pathlib import Path

from corsi.substrate.metering.external_usage import UsageStats, collect_usage
from corsi.substrate.sandbox.client import BrokerClient, SandboxError
from corsi.substrate.sandbox.gateways.local import TASK_MODEL_ADDRESS, TASK_MODEL_TOKEN
from corsi.substrate.sandbox.payload import (
    HISTORY_RESPONSE_BYTES,
    MAX_INLINE_BYTES,
    MAX_INLINE_FILES,
    SETTLEMENT_CLIENT_GRACE_SECONDS,
    SETTLEMENT_SECONDS,
    TASK_DIRECTORY,
    TASK_REQUEST_NAME,
    TASK_REQUEST_PATH,
    TRANSPORT,
    decode_files,
    relative_path,
    stdout_bytes,
)
from corsi.substrate.sandbox.task_workspace import (
    EXECUTION_CONTEXT,
    PATCH_EXPORT_ERROR,
    PATCH_RESULT,
    WORKSPACE_CAPABILITY,
    WORKSPACE_CONTEXT,
    WORKSPACE_STOP_EVENT,
    validate_workspace_harness,
)

TASK_BOOTSTRAP = f"""import os
from pathlib import Path
source = Path('{TASK_REQUEST_PATH}')
destination = source.parent.parent / source.name
source.replace(destination)
os.environ['CORSI_TASK_REQUEST'] = str(destination)
"""


class ExperimentClient(BrokerClient):
    def execute(
        self,
        request,
        *,
        cancelled=lambda: False,
        artifact_archive=None,
        history_query=None,
        worker_source_artifact=None,
        worker_snapshot_id=None,
        worker_entry=None,
    ):
        if request.get("worker_history") is not (True if history_query is not None else None):
            raise ValueError("Worker history requires a bound query port")
        if history_query is not None and "worker_history_v1" not in self.health().get("capabilities", ()):
            raise SandboxError("Broker lacks worker_history_v1")
        self.cancelled = cancelled
        self.wait_deadline = (
            time.monotonic()
            + max(0, request["deadline"] - time.time())
            + SETTLEMENT_SECONDS
            + SETTLEMENT_CLIENT_GRACE_SECONDS
        )
        task = decode_files(request["files"]).get(TASK_REQUEST_NAME)
        task = json.loads(task) if task is not None else {}
        self.required_capabilities = set()
        self.history_query, self.history_sequence = history_query, 1
        if request.get("sandbox_hook") is True:
            self.required_capabilities.add("sandbox_hook_v1")
        effective_worker_artifact = (
            worker_source_artifact if worker_source_artifact is not None else task.get("worker_source_artifact")
        )
        if effective_worker_artifact is not None:
            if task.get("worker_operation") != "edit":
                raise ValueError("Candidate worker artifact requires worker_operation='edit'")
            self.required_capabilities.add("candidate_worker_v1")
        if history_query is not None:
            self.required_capabilities.add("worker_history_v1")
        liteagent_worker = task.get("worker_operation") and task.get("backend") == "liteagent"
        if liteagent_worker:
            self.required_capabilities.add("liteagent_workspace_worker")
        if task.get("worker") is True or liteagent_worker:
            self.required_capabilities.add("native_worker_v1")
        from corsi.agents.registry import harness

        backend = task.get("backend", "liteagent")
        selected = harness(backend)
        if backend == "liteagent":
            self.required_capabilities.add("liteagent_task_gateway")
            if task.get("jev_service"):
                self.required_capabilities.add("liteagent_jev_service")
        if backend == "jiuwenswarm" and task.get("worker_operation") is not None:
            self.required_capabilities.add("jiuwenswarm_worker")
        if "execution" in task:
            self.required_capabilities.add(WORKSPACE_CAPABILITY)
        if selected.wire_api == "responses":
            self.required_capabilities.update(("responses_sse", "physical_max_calls", "responses_tool_policy"))
        if selected.wire_api == "messages":
            self.required_capabilities.add("messages_sse")
        if backend == "claude":
            self.required_capabilities.add("claude_messages")
        if selected.artifact_mounts:
            self.required_capabilities.add(backend.replace("-", "_") + "_artifact")
        if selected.chat_sse_capability:
            self.required_capabilities.update((selected.chat_sse_capability, "physical_max_calls"))
        elif "max_calls" in task:
            self.required_capabilities.add("physical_max_calls")
        try:
            return super().execute(request, cancelled=cancelled, artifact_archive=artifact_archive)
        finally:
            del self.wait_deadline, self.cancelled, self.required_capabilities
            del self.history_query, self.history_sequence

    def _service_history(self, scope):
        if self.history_sequence > 9999:
            raise SandboxError("Worker history transport sequence exhausted")
        request = dict(scope, sequence=self.history_sequence)
        pending = super().call("worker_history", request)
        if "query" not in pending:
            return
        result = self.history_query.query(pending["query"])
        if len(json.dumps(result, ensure_ascii=False).encode()) > HISTORY_RESPONSE_BYTES:
            result = {"error": "Worker history reply exceeds transport limit; request a smaller page"}
        super().call("worker_history", dict(request, response=result))
        self.history_sequence += 1

    def call(self, operation, request):
        while True:
            result = super().call(operation, request)
            if operation == "create" and result.get("corsi_transport") != TRANSPORT:
                raise SandboxError("C transport requires the experiment Broker service; rebuild/recreate Broker")
            if operation == "create":
                capabilities = result.get("corsi_capabilities", [])
                if (
                    not isinstance(capabilities, list)
                    or any(not isinstance(value, str) for value in capabilities)
                    or not getattr(self, "required_capabilities", set()) <= set(capabilities)
                ):
                    raise SandboxError("Broker lacks required Task transport capabilities; rebuild/recreate Broker")
            if operation != "wait" or "result" in result or not hasattr(self, "wait_deadline"):
                return result
            # Keep short HTTP polls local until Broker confirms a terminal result.
            # Returning a near-deadline 'running' reply to the base execute loop
            # races its deadline check and can discard the final billing audit.
            if getattr(self, "cancelled", lambda: False)():
                raise SandboxError("Sandbox execution cancelled during billing settlement")
            if time.monotonic() >= self.wait_deadline:
                raise SandboxError("Broker billing settlement did not finish; retain execution identity")
            if getattr(self, "history_query", None) is not None:
                self._service_history(request)
            time.sleep(0.1)


def client_from_environment():
    return ExperimentClient(
        os.environ["CORSI_BROKER_URL"],
        Path(os.environ["CORSI_BROKER_SECRET_FILE"]).read_text().strip(),
    )


def _worker_scope_limit(limit):
    return ValueError(
        f"Broker Worker edit exceeds {limit}. Narrow editable and readonly Scope "
        "to the project files needed for this edit."
    )


async def run_task(
    adapter,
    source,
    question,
    context=None,
    *,
    worker_operation=None,
    source_artifact=None,
    remaining_timeout=None,
    worker_scope=None,
    history_query=None,
    worker_source_artifact=None,
    worker_snapshot_id=None,
    worker_entry=None,
):
    from corsi.substrate.sandbox.workspace_paths import checked_directory

    started = time.monotonic()
    backend = getattr(adapter, "name", "liteagent")
    from corsi.agents.registry import harness, resolve

    selected = harness(backend)
    if not selected.container_entry or not selected.container_validate:
        raise ValueError("Harness has no registered sandbox entry")
    if source is None:
        if backend != "liteagent":
            raise ValueError(f"{backend} Task requires snapshot resources")
        from corsi.agents.liteagent import RESOURCES

        source = RESOURCES
    root = checked_directory(Path(source))
    if context is None:
        context = {}
    workspace_task = context.get(WORKSPACE_CONTEXT)
    execution = context.get(EXECUTION_CONTEXT)
    patch_result = None
    if workspace_task is not None:
        validate_workspace_harness(selected, worker=worker_operation is not None)
        if execution is None:
            raise ValueError("Git workspace requires a Benchmark execution contract")
        if execution["result"]["kind"] == "git_patch":
            patch_result = PATCH_RESULT
    validation_options = {}
    if backend in {"jiuwenswarm", "jiuwenswarm-source"}:
        validation_options["prompt_profile"] = getattr(adapter, "prompt_profile", None)
    if worker_source_artifact is not None and worker_operation != "edit":
        raise ValueError("Candidate worker artifact requires worker_operation='edit'")
    worker_supported = selected.broker_worker or (
        worker_source_artifact is not None and bool(selected.source_worker_entry)
    )
    if worker_operation is None:
        validator = selected.container_validate
        if workspace_task is not None and selected.workspace_validate:
            validator = selected.workspace_validate
        resolve(validator)(root, **validation_options)
    elif not worker_supported or worker_operation not in ("ask", "edit"):
        raise ValueError("Invalid Broker Worker operation")
    if not isinstance(question, str) or not question.strip():
        raise ValueError("Task prompt must be non-empty")
    editing = worker_operation == "edit"
    if history_query is not None and (not editing or backend != "liteagent"):
        raise ValueError("Worker history is available only in a LiteAgent edit")
    files, size = {}, 0
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("Sandbox resources cannot contain links")
        if path.is_file():
            if editing and len(files) == MAX_INLINE_FILES:
                raise _worker_scope_limit(f"the {MAX_INLINE_FILES}-file request limit")
            name = relative_path(path.relative_to(root).as_posix())
            with path.open("rb") as stream:
                data = stream.read(MAX_INLINE_BYTES - size + 1)
            size += len(data)
            if size > MAX_INLINE_BYTES:
                if editing:
                    raise _worker_scope_limit(f"the {MAX_INLINE_BYTES}-byte workspace limit")
                raise ValueError("Sandbox resources exceed the payload limit")
            files[name] = base64.b64encode(data).decode()
    execution_id = context.get("execution_id") or os.environ.get("CORSI_EXECUTION_ID") or uuid.uuid4().hex
    if worker_operation is not None:
        parent = os.environ.get("CORSI_WORKER_PARENT")
        input_digest = hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()
        binding = hashlib.sha256(json.dumps([parent, input_digest]).encode()).hexdigest()
        execution_id += f":worker:{backend}:{binding}:{uuid.uuid4().hex}"
    deadline = min(
        time.time() + (adapter.timeout if remaining_timeout is None else remaining_timeout),
        float(context.get("deadline", os.environ.get("CORSI_EXECUTION_DEADLINE", "inf"))),
    )
    llm = dict(adapter.llm_config, api_key=TASK_MODEL_TOKEN, base_url=TASK_MODEL_ADDRESS)
    if selected.model_api:
        llm["model_api"] = llm.get("model_api", selected.wire_api) if worker_operation else selected.wire_api
    elif getattr(adapter, "gateway_reasoning_effort", None) is not None:
        llm["reasoning_effort"] = adapter.gateway_reasoning_effort
    if backend == "liteagent":
        llm = dict(
            base_url=llm["base_url"],
            api_key=llm["api_key"],
            protocol="chat_completions",
            llm_max_retries=adapter.llm_config.get("llm_max_retries", 1),
            model_name=adapter.llm_config["model_name"],
            model_api=adapter.llm_config.get("model_api", "auto"),
            max_tokens=adapter.llm_config.get("max_tokens", 4096),
            reasoning_effort=adapter.llm_config.get("reasoning_effort"),
        )
    payload = dict(
        files=files,
        question=question,
        config=llm,
        max_turns=getattr(adapter, "max_turns", None),
        timeout=max(0.001, deadline - time.time()),
        enable_file_tools=getattr(adapter, "enable_file_tools", False),
        upstream_stream=adapter.upstream_stream,
    )
    jev_port = context.get("jev_port")
    if jev_port is not None:
        if backend != "liteagent" or worker_operation is not None:
            raise ValueError("Live JEV service requires a LiteAgent Target")
        try:
            token, model_id = context["jev_token"], context["jev_model_id"]
        except KeyError as exc:
            raise ValueError("Live JEV service requires a token and a model ID") from exc
        payload["jev_service"] = dict(port=jev_port, token=token, model_id=model_id)
    if getattr(adapter, "runtime_identity", None) is not None:
        payload["runtime_identity"] = adapter.runtime_identity
    if workspace_task is not None:
        payload.update(execution=execution, execution_input={"workspace": workspace_task})
    if source_artifact is not None:
        payload["source_artifact"] = source_artifact
    if worker_operation is not None:
        payload["worker_operation"] = worker_operation
        if backend == "liteagent":
            payload["worker_scope"] = worker_scope
    if worker_source_artifact is not None:
        payload["worker_source_artifact"] = worker_source_artifact
    if worker_snapshot_id is not None:
        payload["worker_snapshot_id"] = worker_snapshot_id
    if worker_entry is not None:
        payload["worker_entry"] = worker_entry
    if history_query is not None:
        payload["worker_history"] = True
    max_calls = getattr(adapter, "max_calls", None)
    if selected.wire_api == "responses":
        payload["allow_web_search"] = getattr(adapter, "allow_web_search", False)
    if backend != "liteagent" or any(value is not None for value in (max_calls, worker_operation, workspace_task)):
        payload.update(
            backend=backend,
            deadline=deadline,
            max_calls=adapter.max_turns if max_calls is None else max_calls,
        )
    if backend in {"jiuwenswarm", "jiuwenswarm-source"} and getattr(adapter, "workspace_mode", None) is not None:
        if workspace_task is None:
            raise ValueError("Jiuwen workspace_mode requires a repository workspace")
        payload["workspace_mode"] = adapter.workspace_mode
        payload["workspace_transport"] = adapter.workspace_transport
        if backend == "jiuwenswarm-source" and getattr(adapter, "native_harness", False):
            payload["native_harness"] = True
    if backend in {"jiuwenswarm", "jiuwenswarm-source"} and getattr(adapter, "prompt_profile", None) is not None:
        from corsi.agents.jiuwenswarm.runner import prompt_profile_identity

        payload["prompt_profile"] = adapter.prompt_profile
        profile_identity = getattr(adapter, "profile_identity", None)
        payload["prompt_profile_identity"] = (
            profile_identity if profile_identity is not None else prompt_profile_identity(adapter.prompt_profile)
        )
    entry = selected.container_entry
    if worker_source_artifact is not None:
        container_worker_entry = (
            worker_entry
            if isinstance(worker_entry, str) and ":" in worker_entry and ".py:" not in worker_entry
            else None
        )
        entry = container_worker_entry or selected.source_worker_entry or selected.container_worker_entry
        if not entry:
            raise ValueError("Harness has no registered source Worker entry")
    elif worker_operation and selected.container_worker_entry:
        entry = selected.container_worker_entry
    archived_entries = selected.archived_container_entries if entry == selected.container_entry else ()
    if entry.startswith(("adapters.targets.", "adapters.workers.")):
        archived_entries = ("corsi." + entry, *archived_entries)
    entries = (entry, *archived_entries)
    if workspace_task is not None:
        entries = ("corsi.substrate.sandbox.task_workspace:main",)
    if len(entries) == 1:
        module, function = entries[0].split(":")
        entry_code = f"from {module} import {function} as main"
    else:
        candidates = [tuple(value.split(":")) for value in entries]
        entry_code = (
            "from importlib import import_module\n"
            "from importlib.util import find_spec\n"
            f"for module, function in {candidates!r}:\n"
            "    try:\n"
            "        spec = find_spec(module)\n"
            "    except ModuleNotFoundError as error:\n"
            "        if not module.startswith(error.name + '.'):\n"
            "            raise\n"
            "        continue\n"
            "    if spec is not None:\n"
            "        main = getattr(import_module(module), function, None)\n"
            "        if main is not None:\n"
            "            break\n"
            "else:\n"
            "    raise ImportError('Harness Task entry is absent from the image')"
        )
    if worker_operation == "edit":
        # Broker collects this path even when the Task image lacks the registered entry.
        entry_code = f"Path('{TASK_DIRECTORY}/workspace').mkdir(exist_ok=True)\n" + entry_code
    if patch_result is not None:
        entry_code = f"Path('{TASK_DIRECTORY}/{patch_result}').write_bytes(b'\\x00')\n" + entry_code
    if history_query is not None:
        entry_code = "import corsi.agents.liteagent.runtime.history_tool\n" + entry_code
    encoded_task = json.dumps(payload).encode()
    if editing and len(encoded_task) > MAX_INLINE_BYTES:
        raise _worker_scope_limit(f"the {MAX_INLINE_BYTES}-byte serialized Task limit")
    from corsi.substrate.sandbox.options import request_options

    policy = getattr(adapter, "broker_options", {})
    artifact_archive = None
    if "execution_artifacts" in policy:
        from corsi.substrate.storage.archive import Archive

        directory = context.get("artifact_directory")
        run_id = context.get("run_id")
        if directory is None or run_id is None:
            raise ValueError("Execution artifacts require a managed Target archive")
        artifact_archive = Archive(Path(directory), run_id)
    request = dict(
        run_id=context.get("run_id", "standalone"),
        execution_id=execution_id,
        task_id=context.get("task_id", execution_id),
        profile="container",
        deadline=deadline,
        image=adapter.container_image,
        argv=[
            "/opt/corsi-env/bin/python",
            "-c",
            TASK_BOOTSTRAP + entry_code + "\nmain()\n",
        ],
        files={TASK_REQUEST_NAME: base64.b64encode(encoded_task).decode()},
        result_paths=(
            [patch_result] if patch_result is not None else ["workspace"] if worker_operation == "edit" else []
        ),
        gateway_ref=policy.get("gateway_binding", adapter.llm_config["model_name"]),
        **request_options(policy),
        **({"worker_history": True} if history_query is not None else {}),
    )
    if deadline <= time.time():
        raise TimeoutError("Sandbox execution deadline reached before dispatch")
    client, stopping = client_from_environment(), threading.Event()
    job = asyncio.create_task(
        asyncio.to_thread(
            client.execute,
            request,
            cancelled=stopping.is_set,
            **({"artifact_archive": artifact_archive} if artifact_archive is not None else {}),
            **({"history_query": history_query} if history_query is not None else {}),
            **({"worker_source_artifact": worker_source_artifact} if worker_source_artifact is not None else {}),
            **({"worker_snapshot_id": worker_snapshot_id} if worker_snapshot_id is not None else {}),
            **({"worker_entry": worker_entry} if worker_entry is not None else {}),
        )
    )
    try:
        observed = await asyncio.shield(job)
    except asyncio.CancelledError as exc:
        stopping.set()
        try:
            await job
        except SandboxError:
            pass
        if backend == "liteagent":
            from corsi.agents.liteagent.runtime.audit import read_broker_logs
            from corsi.substrate.sandbox.audit import decode_audit

            scope = {key: request[key] for key in ("run_id", "execution_id")}
            observation = await asyncio.to_thread(client.call, "logs", scope)
            result = observation.get("result") or {}
            audit = decode_audit(observation) or {"records": [], "violations": []}
            _, steps = read_broker_logs(
                result.get("logs") or observation.get("interrupted_task_logs"),
                interruption="cancelled",
            )
            steps.append(dict(type="trusted_model_gateway", **audit))
            usage = collect_usage(audit["records"])
            usage.usage_unknown = True
            exc.target_result = "", steps, usage, "CancelledError: caller cancelled sandbox Task"
        raise
    if worker_operation is not None:
        if any(observed.get(key) != request[key] for key in ("run_id", "execution_id", "task_id")):
            raise ValueError("Worker receipt belongs to another execution or input")
        if not observed.get("cleanup_confirmed"):
            raise ValueError("Worker cleanup is not confirmed")
    result = observed["result"]
    execution_artifacts = observed.get("archived_execution_artifacts", {})
    audit = json.loads(decode_files(result["audit"])["corsi-gateway-audit.json"])
    usage = collect_usage(audit["records"]) if audit["records"] else UsageStats(usage_unknown=True)
    usage.latency_ms = round((time.monotonic() - started) * 1000, 3)
    failed = result["exit_code"] != 0 or result["timed_out"]
    recovered = []
    if backend == "liteagent":
        from corsi.agents.liteagent.runtime.audit import read_broker_logs

        value, recovered = read_broker_logs(result["logs"])
        if failed or not value:
            value = dict(output="", steps=recovered, error="Sandbox task failed or timed out")
    else:
        value = (
            dict(output="", steps=[], error="Sandbox task failed or timed out")
            if failed
            else json.loads(stdout_bytes(base64.b64decode(result["logs"], validate=True)))
        )
    if not isinstance(value.get("output"), str) or not isinstance(value.get("steps"), list):
        raise ValueError("Invalid sandbox task output")
    trusted_types = ("model_usage", "trusted_model_gateway", "task_container")
    steps = [step for step in value["steps"] if isinstance(step, dict) and step.get("type") not in trusted_types]
    steps.extend(dict(type="model_usage", agent_id="trusted-gateway", **r) for r in audit["records"])
    steps.append(
        dict(
            type="task_container",
            profile="container",
            execution_id=execution_id,
            run_id=observed["run_id"],
            name=observed["resources"]["task"],
            image_id=observed["image_id"],
            exit_code=result["exit_code"],
            timed_out=result["timed_out"],
            mounts=(
                int(source_artifact is not None)
                + int(workspace_task is not None)
                + int(worker_source_artifact is not None)
            ),
            model_only_network=True,
            resources=observed["resources"],
            **({"container_resources": observed["container_resources"]} if "container_resources" in observed else {}),
            **({"failure_kind": result["failure_kind"]} if "failure_kind" in result else {}),
            **({"execution_artifacts": execution_artifacts} if execution_artifacts else {}),
            removed=observed["cleanup_confirmed"],
            **(dict(parent=parent, input_digest=input_digest) if worker_operation else {}),
        )
    )
    steps.append(
        dict(
            type="trusted_model_gateway",
            records=audit["records"],
            violations=audit["violations"],
            max_calls=audit.get("max_calls", payload.get("max_calls")),
            **({"budget_exhausted": True} if audit.get("budget_exhausted") else {}),
            **{key: audit[key] for key in ("role_budget_rejections", "task_budget_rejections") if key in audit},
        )
    )
    records = audit["records"]
    recovered = bool(records) and not records[-1].get("error")
    from corsi.substrate.sandbox.audit import recovered_rate_limits

    retried = recovered_rate_limits(records) if backend in {"jiuwenswarm", "jiuwenswarm-source"} else set()
    gateway_errors = audit["violations"] + [
        row["error"]
        for index, row in enumerate(records)
        if row.get("error") and index not in retried and not (recovered and row.get("retryable_timeout") is True)
    ]
    task_error = value.get("error") or ""
    errors = [task_error] if task_error else []
    if audit.get("budget_exhausted"):
        errors.append("Model call budget exhausted")
    if gateway_errors:
        errors.append("TrustedModelGateway: " + "; ".join(gateway_errors))
    can_settle = not failed and patch_result is not None and observed["cleanup_confirmed"] is True
    if can_settle and selected.workspace_patch_stop and not task_error.startswith(PATCH_EXPORT_ERROR):
        stop = resolve(selected.workspace_patch_stop)(steps, audit, max_calls)
        if stop:
            steps.append(dict(type=WORKSPACE_STOP_EVENT, reason=stop))
            errors.clear()
    if execution_artifacts and not execution_artifacts["manifest"]["complete"]:
        errors.append("Required execution evidence is incomplete")
    if patch_result is not None and not errors:
        patch = decode_files(result["files"]).get(patch_result)
        if patch is None or patch == b"\x00":
            errors.append("Repository Target did not export a patch")
        else:
            context[PATCH_RESULT] = patch
    if worker_operation == "edit" and not errors:
        from corsi.adapters.workers.container import restore_workspace

        restore_workspace(root, result["files"])
    return (
        value["output"] if not errors else "",
        steps,
        usage,
        "; ".join(errors) if errors else None,
    )
