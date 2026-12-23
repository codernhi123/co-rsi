# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host supervision for an already materialized LiteAgent candidate."""

import asyncio
import json
import os
import sys
import time
from collections.abc import Mapping
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryFile
from time import perf_counter

from corsi.harness.liteagent import require_chat_completions
from corsi.harness.liteagent.runtime.audit import TaskAudit, interrupted_delegations
from corsi.harness.liteagent.runtime.interactive_sandbox import sandbox_command
from corsi.substrate.process.supervision import ProcessRun, minimal_environment
from corsi.substrate.telemetry.log_redaction import redact


def _secrets(config):
    values = []

    def collect(value):
        if isinstance(value, Mapping):
            for key, item in value.items():
                if isinstance(item, str) and str(key).upper().endswith(
                    ("API_KEY", "TOKEN", "SECRET", "PASSWORD", "BASE_URL")
                ):
                    values.append(item)
                else:
                    collect(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item)

    collect(config)
    collect(os.environ)
    return values


_environment = minimal_environment


@dataclass
class AgentResult:
    status: str = "finished"
    output: str = ""
    messages: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    error_message: str | None = None
    trace_events: list = field(default_factory=list)
    audit: dict = field(default_factory=dict)


def _terminal(value):
    invalid = "Invalid LiteAgent result protocol"
    if not isinstance(value, dict):
        raise ValueError(invalid)
    reason, answer, messages = value.get("stop_reason"), value.get("answer"), value.get("messages")
    if not isinstance(reason, str) or not reason or not isinstance(answer, str):
        raise ValueError(invalid)
    if not isinstance(messages, list) or any(not isinstance(message, dict) for message in messages):
        raise ValueError(invalid)
    if type(value.get("turns")) is not int or value["turns"] < 0:
        raise ValueError(invalid)
    return value


async def execute_candidate(
    source,
    prompt,
    working,
    config,
    *,
    system_prompt_append="",
    enable_file_tools=False,
    model_address,
    task_token,
    session_id=None,
    history=None,
    settle_model=None,
    on_event=None,
):
    llm = config.get("llm", {})
    timeout = config.get("timeout", 300)
    turns = config.get("max_turns", 10)
    require_chat_completions(llm)
    client = {
        "base_url": model_address,
        "api_key": task_token,
        "model_name": llm.get("model_name", "").removeprefix("openai/"),
        "protocol": "chat_completions",
        "llm_max_retries": llm.get("llm_max_retries", 1),
    }
    if model_address == "http://model-egress:8080/v1":
        roles = json.loads(os.environ.get("CORSI_TASK_MODEL_ROLES", "[]"))
        if roles:
            client["role_addresses"] = {role: f"http://model-egress:8080/roles/{role}/v1" for role in roles}
    web = config.get("web", {})
    request = {
        "question": prompt,
        "workspace_dir": str(source),
        "working_dir": str(working),
        "llm_config": client,
        "web_config": web,
        "max_turns": turns,
        "system_prompt_append": system_prompt_append,
        "enable_file_tools": enable_file_tools,
        "editable_paths": config.get("editable_paths"),
        "session_id": session_id,
        "conversation_history": history,
    }
    if config.get("worker_history"):
        request["worker_history_deadline"] = time.time() + timeout
    runtime_tools = config.get("runtime_tools")
    if runtime_tools is not None:
        request["runtime_tools"] = runtime_tools
    secrets = _secrets((config, client))
    if isinstance(runtime_tools, Mapping) and runtime_tools.get("token"):
        secrets.append(runtime_tools["token"])
    if config.get("jev_token"):
        secrets.append(config["jev_token"])
    environment = _environment()
    if config.get("corpus_dir"):
        environment["CORSI_CORPUS_DIR"] = config["corpus_dir"]
    if config.get("jev_endpoint"):
        environment.update(
            CORSI_JEV_ENDPOINT_URL=config["jev_endpoint"],
            CORSI_JEV_MODEL_ID=config["jev_model_id"],
            CORSI_JEV_TOKEN=config["jev_token"],
        )
    process = ProcessRun()
    started = perf_counter()
    cancelled = None
    value = None
    error = None
    with TemporaryFile(mode="w+", encoding="utf-8") as stream:
        events = TaskAudit(stream, secrets, on_event)
        try:
            entry = Path(__file__).resolve().with_name("run_agent.py")
            command = [sys.executable, "-I", "-B", str(entry)]
            async with AsyncExitStack() as stack:
                if config.get("interactive_sandbox"):
                    command, request = await stack.enter_async_context(sandbox_command(source, entry, request))
                _, stderr = await process.execute(
                    command,
                    json.dumps(request).encode("utf-8"),
                    cwd=working,
                    env=environment,
                    timeout=timeout,
                    output_limit=4 * 1024 * 1024,
                    fail_on_output_limit=True,
                    on_stdout=events.receive,
                )
            if process.process.returncode:
                detail = stderr.decode("utf-8", errors="replace")[-4000:]
                if config.get("interactive_sandbox") and not events.events and 'File "/candidate/' not in detail:
                    error = "EnvironmentInfrastructureError: isolated LiteAgent startup failed: " + detail
                else:
                    raise RuntimeError("LiteAgent process failed: " + detail)
            else:
                value = _terminal(events.result)
        except asyncio.CancelledError as exc:
            cancelled = exc
            error = "CancelledError: caller cancelled LiteAgent"
        except Exception as exc:
            from corsi.contracts.evaluation import ExecutionUncertain

            if isinstance(exc, ExecutionUncertain):
                raise
            error = redact(f"{type(exc).__name__}: {exc}", secrets)
        finally:
            audit = {}
            if settle_model is not None:
                settled, cleanup_cancelled = await settle_model()
                audit = redact(settled, secrets)
                if cleanup_cancelled is not None:
                    cancelled = cleanup_cancelled
                    error = "CancelledError: caller cancelled LiteAgent"
        if value and value["stop_reason"] != "completed":
            error = error or value["stop_reason"]
        if value is None:
            for event in interrupted_delegations(
                events.events,
                "cancelled" if cancelled is not None else "interrupted",
            ):
                events.record(event)
        records = audit.get("records", [])
        recovered = bool(records) and not records[-1].get("error")
        failures = audit.get("violations", []) + [
            record["error"]
            for record in records
            if record.get("error") and not (recovered and record.get("retryable_timeout"))
        ]
        if failures:
            error = "; ".join(filter(None, (error, "TrustedModelGateway: " + "; ".join(failures))))
        trace_complete = value is not None and any(e["kind"] == "run_end" for e in events.events)
        result = AgentResult(
            status="error" if error else "finished",
            output=value["answer"] if value else "",
            messages=value["messages"] if value else events.messages,
            usage=dict(
                model_calls=records,
                turns=value["turns"] if value else 0,
                trace_complete=trace_complete,
                interrupted=value is None,
                audit_recovered=value is None and bool(events.events),
                latency_ms=round((perf_counter() - started) * 1000, 3),
            ),
            error_message=error,
            trace_events=events.events,
            audit=audit,
        )
    if cancelled is not None:
        cancelled.agent_result = result
        raise cancelled
    return result
