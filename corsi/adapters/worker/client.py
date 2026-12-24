# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Dispatch Agent Worker calls and return checked workspace and usage records."""

import asyncio
import inspect
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from corsi.adapters.shared.backends import create_worker
from corsi.adapters.shared.candidate_artifact import pack_candidate_files
from corsi.adapters.worker.workspace.staging import ScopeSpec, scope_guard, tree
from corsi.contracts.models import validate_relative_path
from corsi.harness.harness_options import native_llm, native_options, normalize_native
from corsi.harness.registry import harness
from corsi.harness.worker_options import (
    normalize_worker,
    operation_config,
)
from corsi.substrate.configuration import text
from corsi.substrate.metering.external_usage import usage_is_complete
from corsi.substrate.process.environment import environment_value
from corsi.substrate.telemetry.log_redaction import redact


def format_messages_instruction(messages):
    """Convert chat messages into a worker instruction, preserving role headers when multi-turn."""
    if not isinstance(messages, list):
        raise ValueError("Agent invocation requires an instruction")
    multi_turn = any(isinstance(message, dict) and message.get("role") == "assistant" for message in messages)
    role_labels = {"system": "System", "user": "User", "assistant": "Assistant"}
    parts = []
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("Agent invocation messages must be mappings")
        content = message.get("content")
        if not isinstance(content, str):
            raise ValueError("Agent invocation message content must be a string")
        if multi_turn:
            role = str(message.get("role") or "user").strip().lower()
            label = role_labels.get(role, role.capitalize() or "User")
            parts.append(f"### {label}\n{content}")
        else:
            parts.append(content)
    return "\n\n".join(parts) if multi_turn else "\n".join(parts)


@dataclass(frozen=True)
class CandidateWorkerSpec:
    snapshot_id: str | None = None
    source_artifact: dict | None = None
    source_files: dict[str, bytes] | None = None
    entry: str | None = None

    @property
    def has_source(self) -> bool:
        return self.source_artifact is not None or self.source_files is not None


class AgentClient:
    implementation_dependencies = (normalize_worker, operation_config)
    metering = "external"
    usage_protocol = "corsi.external-agent.v1"
    retry_safe = False

    @staticmethod
    def configured_operations(config):
        return config["operations"]

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        if "execution_artifacts" in config:
            raise ValueError("Configure execution_artifacts on a managed Target")
        backend = config.get("backend", "liteagent")
        selected = harness(backend)
        if backend == "jiuwenswarm":
            from corsi.adapters.worker.jiuwenswarm.worker import normalize_worker_execution

            config, _ = normalize_worker_execution(config)
        if config.get("container_image"):
            raise ValueError("Legacy Broker container_image Worker execution has been retired; use transport='acp'")
        task_isolation = (
            "container_image",
            "enable_file_tools",
            "model_only_network",
            "trusted_model_gateway",
            "prompt_profile",
            "prompt_profile_identity",
        )
        if any(key in config for key in task_isolation):
            raise ValueError("Task container isolation is not a Worker option")
        if config.get("enable_file_tools") or selected.worker is None:
            raise ValueError("Selected Harness does not provide a Worker")
        if any(key in config for key in selected.task_options):
            raise ValueError("Task-only options are not Worker options")
        result = normalize_worker(config, lambda options: normalize_native(options, base_dir))
        if result.get("source") == "candidate_snapshot" and not result.get("container_image"):
            raise ValueError("Candidate snapshot Worker requires a container_image")
        if backend == "codex" and result["allow_web_search"]:
            raise ValueError("Codex Worker requires disabled web search")
        return result

    def __init__(self, **config):
        self.config = self.normalize_config(config, base_dir=Path.cwd())

    async def invoke(
        self,
        *,
        messages=None,
        operation="ask",
        instruction=None,
        files=None,
        editable=None,
        scope=None,
        history_query=None,
        worker_snapshot_id=None,
        worker_source_artifact=None,
        worker_source_files=None,
        worker_entry=None,
    ):
        if instruction is None:
            instruction = format_messages_instruction(messages)
        text(instruction, "instruction")
        config = operation_config(self.config, operation)
        if history_query is not None:
            if operation != "edit" or config["backend"] != "liteagent" or not config.get("container_image"):
                raise ValueError("Worker history queries require a Broker LiteAgent edit")
        if worker_source_artifact is not None or worker_source_files is not None:
            if operation != "edit":
                raise ValueError("Candidate worker source requires operation='edit'")
            if not config.get("container_image"):
                raise ValueError("Candidate worker source requires container_image")
        # Managed preflight runs supervised subprocesses through a synchronous
        # CLI API. Keep it outside this Worker's active asyncio event loop.
        llm = await asyncio.to_thread(native_llm, config)
        scope_options = dict(scope=scope) if scope is not None else {}
        if operation == "workspace_turn":
            from corsi.adapters.worker.liteagent.worker import workspace_turn

            result = await asyncio.to_thread(workspace_turn, llm, config["timeout"], instruction)
            return redact(result, [llm.get("api_key"), llm.get("base_url")])
        if history_query is not None:
            scope_options["history_query"] = history_query
        if any(
            value is not None
            for value in (worker_snapshot_id, worker_source_artifact, worker_source_files, worker_entry)
        ):
            scope_options["candidate_worker"] = CandidateWorkerSpec(
                snapshot_id=worker_snapshot_id,
                source_artifact=worker_source_artifact,
                source_files=worker_source_files,
                entry=worker_entry,
            )
        if config.get("upstream_stream") and not config.get("container_image") and config["backend"] != "liteagent":
            from corsi.adapters.worker.streaming import worker_gateway

            external = not harness(config["backend"]).model_api
            gateway_llm = dict(llm)
            if "reasoning_effort" in config:
                gateway_llm["reasoning_effort"] = config["reasoning_effort"]
            cancelled = None
            with worker_gateway(
                gateway_llm,
                config.get("max_calls", config["max_turns"]),
                config["timeout"],
                downstream_sse=external,
            ) as (routed, audit):
                if external:
                    routed = {key: routed[key] for key in ("api_key", "base_url", "model_name", "max_tokens")}
                try:
                    result = await self._invoke_worker(routed, operation, instruction, files, editable, **scope_options)
                except asyncio.CancelledError as exc:
                    cancelled = exc
                    result = getattr(exc, "agent_result", None) or dict(
                        output="",
                        files={},
                        error="Agent invocation cancelled",
                        records=[],
                        agent_usage={},
                    )
            # The loopback context has now settled already-dispatched requests.
            # Never substitute the native summary, including on cancellation.
            from corsi.substrate.metering.external_usage import collect_usage

            usage = collect_usage(audit["records"])
            executed = bool(result["records"]) and all(
                r.get("execution_completed") and not r.get("error") and (operation != "edit" or r.get("committed"))
                for r in result["records"]
            )
            clean_gateway = not audit.get("violations") and all(not r.get("error") for r in audit["records"])
            result["agent_usage"].update(
                usage=dict(input_tokens=usage.prompt_tokens, output_tokens=usage.completion_tokens),
                model=llm["model_name"],
                call_count=usage.llm_calls,
                complete=cancelled is None
                and result.get("error") is None
                and executed
                and clean_gateway
                and usage_is_complete(usage),
            )
            result["upstream_gateway"] = audit
            result = redact(result, [llm.get("api_key"), llm.get("base_url")])
            if cancelled is not None:
                cancelled.agent_result = result
                raise cancelled
            return result
        return await self._invoke_worker(llm, operation, instruction, files, editable, **scope_options)

    async def _invoke_worker(
        self,
        llm,
        operation,
        instruction,
        files,
        editable,
        scope=None,
        history_query=None,
        candidate_worker=None,
    ):
        config = operation_config(self.config, operation)
        backend = config["backend"]
        from corsi.harness.registry import HARNESSES

        selected_entry = HARNESSES.get(backend)
        declared_transport = config.get("transport")
        effective_transport = declared_transport or (
            selected_entry.transport
            if selected_entry is not None
            and selected_entry.task == "corsi.adapters.target.agent:AgentTarget"
            and selected_entry.transport in ("acp", "command")
            else None
        )
        if effective_transport in ("acp", "command"):
            from corsi.adapters.worker.agent import ACPWorker

            if backend == "codex" and config.get("allow_web_search"):
                raise ValueError("Codex Worker requires disabled web search")
            acp_backend = str(config.get("acp_backend") or backend)
            worker = ACPWorker(
                acp_backend,
                dict(llm, timeout=config.get("timeout")),
                adapter_command=config.get("acp_command") or (),
                max_turns=config.get("max_turns"),
                transport_kind=effective_transport,
                gateway_url=config.get("gateway_url"),
            )
        else:
            options = native_options(config)
            if "worker_execution" in config:
                options["worker_execution"] = config["worker_execution"]
            if backend == "liteagent" and "edit_max_turns" in config:
                options["scoped_edits"] = True
            worker = create_worker(llm, backend, **options)
        from corsi.substrate.sandbox.options import broker_options

        worker.broker_options = broker_options(config)
        edit_params = inspect.signature(worker.aedit).parameters if operation == "edit" else {}
        accepts_extra = any(
            param.kind == inspect.Parameter.VAR_KEYWORD for param in edit_params.values()
        )
        if operation == "edit" and candidate_worker is not None and candidate_worker.has_source:
            if not accepts_extra:
                supports_artifact = candidate_worker.source_artifact is None or "worker_source_artifact" in edit_params
                supports_files = (
                    candidate_worker.source_files is None
                    or "worker_source_files" in edit_params
                    or "worker_source_artifact" in edit_params
                )
                if not (supports_artifact and supports_files):
                    raise ValueError("Selected Worker backend does not support candidate snapshot source execution")
        dispatched_candidate_worker = False
        output, changed, error, cancelled = "", {}, None, None
        try:
            if operation == "ask":
                output = await worker.aask(instruction)
            elif operation == "edit":
                invalid = "Invalid Agent edit scope"
                if not isinstance(files, dict) or not isinstance(editable, list) or not editable:
                    raise ValueError(invalid)
                invalid_paths = any(not isinstance(path, str) for path in editable)
                if invalid_paths or len(set(editable)) != len(editable):
                    raise ValueError(invalid)
                for path in editable:
                    validate_relative_path(path)
                permissions = ScopeSpec(editable, [], []) if scope is None else ScopeSpec(**scope)
                if permissions.editable_globs != editable:
                    raise ValueError("Worker editable scope differs from its trusted Scope")
                guard = scope_guard(permissions)
                with TemporaryDirectory(prefix="corsi-native-client-") as temporary:
                    root = Path(temporary)
                    for name, content in files.items():
                        validate_relative_path(name)
                        if not isinstance(content, bytes):
                            raise ValueError("Agent files must be bytes")
                        path = root / name
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(content)
                    if tree(root) != files:
                        raise ValueError("Agent file aliases are not supported")
                    if scope is None:
                        permissions.readonly_globs = sorted(p for p in files if guard.resolve(p) != "editable")
                    elif any(guard.resolve(p) not in ("editable", "readonly") for p in files):
                        raise ValueError("Worker received an invisible resource")
                    artifact_dir = environment_value("CORSI_CANDIDATE_WORKER_ARTIFACTS")
                    worker_source_artifact = candidate_worker.source_artifact if candidate_worker else None
                    worker_source_files = candidate_worker.source_files if candidate_worker else None
                    worker_snapshot_id = candidate_worker.snapshot_id if candidate_worker else None
                    worker_entry = candidate_worker.entry if candidate_worker else None
                    if worker_source_artifact is None and worker_source_files is not None and artifact_dir:
                        worker_source_artifact = pack_candidate_files(worker_source_files, artifact_dir)
                    edit_kwargs = {"history_query": history_query} if history_query is not None else {}
                    for key, value in (
                        ("worker_snapshot_id", worker_snapshot_id),
                        ("worker_source_artifact", worker_source_artifact),
                        ("worker_entry", worker_entry),
                    ):
                        if value is not None and (accepts_extra or key in edit_params):
                            edit_kwargs[key] = value
                    if worker_source_files is not None and worker_source_artifact is None:
                        if accepts_extra or "worker_source_files" in edit_params:
                            edit_kwargs["worker_source_files"] = worker_source_files
                    dispatched_candidate_worker = bool(
                        candidate_worker is not None
                        and candidate_worker.has_source
                        and ("worker_source_artifact" in edit_kwargs or "worker_source_files" in edit_kwargs)
                    )
                    await worker.aedit(root, instruction, permissions, **edit_kwargs)
                    output = worker.records[-1]["output"] if worker.records else ""
                    changed = tree(root)
            else:
                raise ValueError("Unknown native Agent operation")
        except asyncio.CancelledError as exc:
            cancelled, error = exc, "Agent invocation cancelled"
        except Exception:
            error = "Native Agent operation failed; inspect redacted worker records"
        records = worker.records
        usages = [record["usage"] for record in records]
        complete = bool(usages) and error is None and all(usage_is_complete(usage) for usage in usages)
        complete = complete and all(
            record.get("execution_completed")
            and not record.get("error")
            and (operation != "edit" or record.get("committed"))
            for record in records
        )
        emit_worker_snapshot = (
            dispatched_candidate_worker
            and candidate_worker is not None
            and candidate_worker.snapshot_id is not None
        )
        result = dict(
            output=output,
            files=changed if error is None else {},
            error=error,
            records=[dict(record, usage=asdict(record["usage"])) for record in records],
            agent_usage=dict(
                usage=dict(
                    input_tokens=sum(u.prompt_tokens for u in usages),
                    output_tokens=sum(u.completion_tokens for u in usages),
                ),
                complete=complete,
                call_count=sum(u.llm_calls for u in usages),
                model=llm["model_name"],
            ),
            **({"worker_snapshot_id": candidate_worker.snapshot_id} if emit_worker_snapshot else {}),
        )
        for record in records:
            for step in record.get("trace_events", []):
                if step.get("type") == "task_container":
                    result["sandbox"] = dict(step, cleanup_confirmed=step["removed"])
                elif step.get("type") == "trusted_model_gateway":
                    result["upstream_gateway"] = step
        if cancelled is not None:
            cancelled.agent_result = result
            raise cancelled
        return result
