# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Target adapter for CO-RSI's built-in LiteAgent."""

import asyncio
from copy import deepcopy
from pathlib import Path
from time import perf_counter, time

from corsi.harness.liteagent import RESOURCES, require_chat_completions
from corsi.harness.request_options import validate_execution_options
from corsi.substrate.metering.external_usage import UsageStats, collect_usage
from corsi.substrate.sandbox.gateways.local import run_chat_task
from corsi.substrate.sandbox.workspace_paths import checked_directory
from corsi.substrate.telemetry.log_redaction import redact


def _validate_resources(read, paths):
    from io import StringIO

    import yaml

    from corsi.harness.components import validate_agent
    from corsi.harness.liteagent.resources.runtime.workspace import (
        RESERVED_RAILS,
        parse_role,
        selected_tools,
        skill_description,
    )

    required = {
        "agent.yaml",
        "runtime/agent.py",
        "runtime/__init__.py",
        *(f"rails/{name}.py" for name in RESERVED_RAILS),
    }
    if "runtime-layout.txt" in paths:
        if read("runtime-layout.txt").strip() != b"package-v1":
            raise ValueError("Unsupported LiteAgent runtime layout")
    missing = required - paths
    if missing:
        raise ValueError(f"Candidate missing required resource: {sorted(missing)[0]}")
    try:
        config = validate_agent(read("agent.yaml"))
        selected_tools(read, paths, config.get("tools", []))
        rails = config.get("rails", [])
        if RESERVED_RAILS.intersection(rails):
            raise ValueError("Agent configuration cannot explicitly select built-in Rails")
        required = {config.get("prompts", {}).get("system", "prompts/system.md")}
        required.update(f"rails/{name}.py" for name in rails)
        required.update(f"sub_agents/{name}.md" for name in config.get("sub_agents", []))
        required.update(f"skills/{name}/SKILL.md" for name in config.get("skills", []))
        missing = required - paths
        if missing:
            raise ValueError(f"Candidate missing selected LiteAgent resource: {sorted(missing)[0]}")
        for path in sorted(paths):
            parts = path.split("/")
            if len(parts) == 3 and parts[0] == "skills" and parts[2] == "SKILL.md":
                skill_description(StringIO(read(path).decode("utf-8")), parts[1])
            if len(parts) == 2 and parts[0] == "sub_agents" and path.endswith(".md"):
                parse_role(read(path).decode("utf-8"), Path(path).stem)
    except yaml.YAMLError as exc:
        raise ValueError("Invalid LiteAgent resource YAML") from exc


def validate_candidate(files, config):
    _validate_resources(lambda path: files[path].content, files.keys())


def validate_directory(root):
    from corsi.harness.liteagent.resources.runtime.workspace import resource_path

    root = Path(root)
    paths = {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}
    _validate_resources(lambda path: resource_path(root, path).read_bytes(), paths)


class LiteAgentAdapter:
    name = "liteagent"

    def __init__(
        self,
        llm_config,
        *,
        max_turns=3,
        timeout=120,
        container_image=None,
        enable_file_tools=False,
        model_only_network=False,
        trusted_model_gateway=False,
        upstream_stream=False,
        max_calls=None,
        interactive_sandbox=False,
        broker_owned=False,
        web=None,
        on_event=None,
    ):
        validate_execution_options(llm_config, max_turns, timeout)
        require_chat_completions(llm_config)
        self.llm_config = deepcopy(dict(llm_config))
        self.max_turns = max_turns
        self.timeout = timeout
        self.container_image = container_image
        self.enable_file_tools = enable_file_tools
        self.model_only_network = model_only_network
        self.trusted_model_gateway = trusted_model_gateway
        self.upstream_stream = upstream_stream
        self.max_calls = max_calls
        self.interactive_sandbox = interactive_sandbox
        self.broker_owned = broker_owned
        self.web = deepcopy(web) if web and not interactive_sandbox else {}
        self.on_event = on_event
        if max_calls is not None and (type(max_calls) is not int or max_calls <= 0):
            raise ValueError("max_calls must be a positive integer")
        if not isinstance(upstream_stream, bool) or (upstream_stream and not trusted_model_gateway):
            raise ValueError("Target upstream streaming requires the trusted gateway")
        gateway_error = "Container trusted gateway requires model-only networking"
        if not isinstance(trusted_model_gateway, bool):
            raise ValueError(gateway_error)
        if trusted_model_gateway and container_image and not model_only_network:
            raise ValueError(gateway_error)
        if not isinstance(enable_file_tools, bool) or not isinstance(model_only_network, bool):
            raise ValueError("Task tool/network options must be boolean")
        if model_only_network and not container_image:
            raise ValueError("Model-only networking requires a task container")
        if interactive_sandbox and any((container_image, broker_owned, enable_file_tools)):
            raise ValueError("Isolated interactive LiteAgent is a host Target with file tools disabled")

    def run_task(self, materialized_dir, task_prompt, working_dir, ctx=None):
        return asyncio.run(self.arun_task(materialized_dir, task_prompt, working_dir, ctx))

    async def arun_task(self, materialized_dir, task_prompt, working_dir, ctx=None):
        if self.container_image:
            raise ValueError(
                "Legacy Broker container execution for LiteAgent has been retired; "
                "use zero-image ACP transport (corsi liteagent-acp)."
            )
        return await self.run_host(materialized_dir, task_prompt, working_dir, ctx)

    async def run_host(self, materialized_dir, task_prompt, working_dir, ctx):
        usage = UsageStats()
        started = perf_counter()
        execution_started = False
        secrets = [self.llm_config.get("api_key"), self.llm_config.get("base_url")]
        try:
            from corsi.harness.liteagent.runtime.process import execute_candidate

            candidate_path = RESOURCES if materialized_dir is None else Path(materialized_dir)
            candidate = checked_directory(candidate_path)
            working = Path(working_dir).resolve(strict=True)
            if not candidate.is_dir() or not working.is_dir():
                raise ValueError("Candidate and task workspace must be directories")
            if candidate == working or candidate in working.parents or working in candidate.parents:
                raise ValueError("Candidate and task workspace must be separate trees")
            if not isinstance(task_prompt, str) or not task_prompt.strip():
                raise ValueError("Task prompt must be non-empty")
            validate_directory(candidate)
            if self.interactive_sandbox and not (ctx or {}).get("runtime_tools"):
                raise ValueError("Isolated interactive LiteAgent requires a simulator endpoint")
            timeout = self.timeout
            if ctx and ctx.get("deadline") is not None:
                timeout = min(timeout, ctx["deadline"] - time())
                if timeout <= 0:
                    raise TimeoutError("LiteAgent execution deadline reached before dispatch")
            execution_started = True
            result = await run_chat_task(
                execute_candidate,
                candidate,
                task_prompt,
                working,
                dict(
                    llm=self.llm_config,
                    web=self.web,
                    max_turns=self.max_turns,
                    max_calls=self.max_calls,
                    timeout=timeout,
                    upstream_stream=self.upstream_stream,
                    jev_endpoint=(ctx or {}).get("jev_endpoint"),
                    jev_model_id=(ctx or {}).get("jev_model_id"),
                    jev_token=(ctx or {}).get("jev_token"),
                    corpus_dir=(ctx or {}).get("corpus_dir"),
                    runtime_tools=(ctx or {}).get("runtime_tools"),
                    **({"interactive_sandbox": True} if self.interactive_sandbox else {}),
                ),
                enable_file_tools=self.enable_file_tools,
                broker_owned=self.broker_owned,
                on_event=self.on_event,
            )
            answer, steps, usage, error = _receipt(result)
            if error == "max_turns_reached":
                allow_empty = (ctx or {}).get("allow_no_final_text") is True
                error = None if allow_empty else "llm_error: model returned no final answer text"
            return answer, steps, usage, error
        except asyncio.CancelledError as exc:
            result = getattr(exc, "agent_result", None)
            answer, steps, usage, _ = _receipt(result) if result else ("", [], UsageStats(), None)
            usage.usage_unknown = True
            exc.target_result = (answer, steps, usage, "CancelledError: caller cancelled Target")
            raise
        except Exception as exc:
            from corsi.contracts.evaluation import ExecutionUncertain

            if isinstance(exc, ExecutionUncertain):
                raise
            usage.usage_unknown |= execution_started
            return "", [], usage, redact(f"{type(exc).__name__}: {exc}", secrets)
        finally:
            usage.latency_ms = round((perf_counter() - started) * 1000, 3)


def _receipt(result):
    calls = result.audit.get("records", [])
    usage = collect_usage(calls) if calls else UsageStats(usage_unknown=True)
    if any(record.get("error") and record.get("terminal_usage") is False for record in calls):
        usage.usage_unknown = True
    steps = [{"type": "message", "agent_id": "liteagent", "message": message} for message in result.messages]
    steps.extend({"type": "runtime_event", "agent_id": "liteagent", "record": event} for event in result.trace_events)
    for record in calls:
        steps.append({"type": "model_usage", "agent_id": "trusted-gateway", **record})
    if result.audit:
        steps.append({"type": "trusted_model_gateway", **result.audit})
    return result.output, steps, usage, result.error_message
