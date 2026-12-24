# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real Process CLI Target prototype; shared frozen contracts remain external."""

import asyncio
import json
import os
import re
import shutil
import sys
import uuid
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from time import perf_counter, time
from types import SimpleNamespace

import yaml

from corsi.adapters.target.harness.dispatch import HarnessTaskRunner, dispatch_task
from corsi.adapters.target.harness.source import SourceArtifactTarget
from corsi.harness.assets import asset
from corsi.harness.jiuwenswarm import materialize_benchmark
from corsi.harness.jiuwenswarm.source import CORE_FILE
from corsi.harness.jiuwenswarm.source.build import candidate_artifact
from corsi.harness.request_options import validate_execution_options
from corsi.substrate.json_io import load_json_strict, write_json_atomic
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.process.supervision import ProcessRun
from corsi.substrate.sandbox.workspace_paths import checked_directory
from corsi.substrate.telemetry.log_redaction import redact

from .runtime import ENTRY, TEAM_ENTRY
from .runtime.profile import AUDIT_ENV, MANIFEST_ENV, deploy_profile, validate_profile
from .runtime.profile import prompt_profile_identity as prompt_profile_identity
from .task_policy import AGENT_DECLARATION, WORKSPACE_MODE, WORKSPACE_TOOLS, skill_path, system_prompt_path

_SOURCE_REFERENCES = load_json_strict(asset("sources").read_bytes())
SWARM_PIN = _SOURCE_REFERENCES["jiuwenswarm"]["commit"]
CORE_PIN = _SOURCE_REFERENCES["agent-core"]["commit"]


def validate_model_options(config):
    if set(config) - {"api_key", "base_url", "model_name", "max_tokens"}:
        raise ValueError("Unsupported JiuwenSwarm model options; use api_key, base_url, model_name and max_tokens")


async def verify_source(upstream, pin, resources, *, timeout=60):
    """Bounded, cancellable source checks; never block the event loop with Git."""
    git = [
        "git",
        "-c",
        f"safe.directory={upstream.as_posix()}",
        "-c",
        "filter.lfs.process=",
        "-c",
        "filter.lfs.clean=",
        "-c",
        "filter.lfs.smudge=",
        "-c",
        "filter.lfs.required=false",
        "-C",
        str(upstream),
    ]
    deadline = perf_counter() + timeout

    async def command(arguments):
        remaining = deadline - perf_counter()
        if remaining <= 0:
            raise TimeoutError("JiuwenSwarm source preflight deadline exceeded")
        run = ProcessRun()
        stdout, _ = await run.execute(
            git + arguments,
            b"",
            cwd=upstream,
            env=dict(os.environ),
            timeout=remaining,
            output_limit=1024 * 1024,
            fail_on_output_limit=True,
        )
        if run.cleanup_error:
            raise RuntimeError("Source preflight process cleanup failed")
        if run.process.returncode:
            raise ValueError("Upstream source check failed or tracked execution resources changed")
        return stdout.decode("utf-8", errors="strict").strip()

    if await command(["rev-parse", "HEAD"]) != pin:
        raise ValueError("Upstream reference commit changed")
    await command(["diff", "--quiet", "HEAD", "--", *resources])
    if await command(["ls-files", "--others", "--exclude-standard", "--", *resources]):
        raise ValueError("Untracked files in upstream execution resources")


def merge_config(base, patch):
    result = deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = merge_config(result[key], value)
        else:
            result[key] = deepcopy(value)
    return result


def final_answer(records):
    """Match upstream RunSummary.final_answer; retain complete output in records.

    Process CLI result.output also contains pre-tool commentary. CO-RSI's answer
    is the assistant segment after the last tool call, not that whole transcript.
    """
    deltas, final = "", ""
    for row in records:
        kind, payload = row.get("event_type"), row.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        if kind == "chat.tool_call":
            deltas, final = "", ""
        elif kind in {"chat.delta", "chat.final"}:
            text = next(
                (
                    payload[key]
                    for key in ("delta", "content", "text", "message", "answer")
                    if isinstance(payload.get(key), str) and payload[key]
                ),
                "",
            )
            if kind == "chat.delta":
                deltas += text
            elif text:
                final = text
    if final and final.startswith(deltas):
        return final
    if final and final not in deltas:
        return deltas + final
    return deltas or final or ""


def _agent_selection(paths, read, allowed_tools):
    from corsi.harness.jiuwenswarm import validate_agent

    if AGENT_DECLARATION in paths:
        return validate_agent(read(AGENT_DECLARATION))
    skills = sorted(
        path.split("/")[1]
        for path in paths
        if path.startswith("skills/") and path.count("/") == 2 and path.endswith("/SKILL.md")
    )
    if any(not re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in skills):
        raise ValueError("Candidate skills must be explicit safe directory names")
    return dict(tools=sorted(allowed_tools), skills=skills)


def _resource_selection(paths, read, allowed_tools):
    agent = _agent_selection(paths, read, allowed_tools)
    prompt = system_prompt_path(agent)
    if not read(prompt).decode("utf-8").strip():
        raise ValueError("Missing or empty selected system instruction")
    tools, skills = agent.get("tools"), agent.get("skills")
    if not isinstance(tools, list) or any(not isinstance(name, str) for name in tools):
        raise ValueError("Candidate tools must be an explicit string list")
    if set(tools) - set(allowed_tools) or len(set(tools)) != len(tools):
        raise ValueError("Candidate tools exceed adapter policy or contain duplicates")
    if not isinstance(skills, list) or any(
        not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", name) for name in skills
    ):
        raise ValueError("Candidate skills must be explicit safe directory names")
    if len(set(skills)) != len(skills):
        raise ValueError("Duplicate Skill selection")
    for name in skills:
        skill = skill_path(name)
        if skill not in paths:
            raise ValueError(f"Missing selected Skill: {name}")
        text = read(skill).decode("utf-8")
        pieces = text.split("---", 2)
        metadata = yaml.safe_load(pieces[1]) if text.startswith("---") and len(pieces) == 3 else None
        invalid_skill = f"Invalid Skill front matter: {name}"
        if not isinstance(metadata, dict) or metadata.get("name") != name:
            raise ValueError(invalid_skill)
        description = metadata.get("description")
        if not isinstance(description, str) or not description.strip() or not pieces[2].strip():
            raise ValueError(invalid_skill)
    if skills and "read_file" not in tools:
        raise ValueError("Selected Skills require read_file for progressive disclosure")
    return tools, skills


def load_agent_resources(candidate, allowed_tools):
    candidate = checked_directory(candidate)

    def read(path):
        resource = candidate / path
        if not resource.is_file():
            raise ValueError(f"Missing candidate resource: {path}")
        return resource.read_bytes()

    paths = {path.relative_to(candidate).as_posix() for path in candidate.rglob("*") if path.is_file()}
    return _resource_selection(paths, read, allowed_tools)


def validate_candidate(files, config):
    def read(path):
        if path not in files:
            raise ValueError(f"Missing candidate resource: {path}")
        return files[path].content

    try:
        read("config/config.yaml")
        profile = config.get("prompt_profile")
        if profile in ("qa_text_v1", "qa_skill_v1"):
            read("agent.yaml")
        defaults = () if profile == "qa_text_v1" else ("read_file",)
        _resource_selection(files, read, config.get("allowed_tools", defaults))
        if "team.yaml" in files:
            from corsi.harness.jiuwenswarm.team_policy import validate_team

            validate_team(files["team.yaml"].content)
    except yaml.YAMLError as exc:
        raise ValueError("Invalid JiuwenSwarm resource YAML") from exc


def parse_response(stdout, returncode, request_id):
    """Validate one terminal result and use its cumulative usage exactly once."""
    lines = stdout.splitlines()
    if not lines or any(not line.strip() for line in lines):
        raise ValueError("Missing JSONL records or empty record")
    records = [load_json_strict(line) for line in lines]
    if any(not isinstance(row, dict) for row in records):
        raise ValueError("JSONL record must be an object")
    if [i for i, row in enumerate(records) if row.get("type") == "result"] != [len(records) - 1]:
        raise ValueError("Expected exactly one terminal result at the end")
    sessions = {row["session_id"] for row in records if row.get("session_id") is not None}
    for index, row in enumerate(records):
        invalid_record = "Invalid record sequence, identity, version or type"
        sequence = row.get("sequence")
        if type(sequence) is not int or sequence != index or row.get("request_id") != request_id:
            raise ValueError(invalid_record)
        if row.get("schema_version") != "0.1" or row.get("type") not in {"event", "result"}:
            raise ValueError(invalid_record)
    terminal = records[-1]
    if terminal.get("status") not in {"completed", "failed", "cancelled", "timed_out"}:
        raise ValueError("Missing or invalid terminal status")
    if type(terminal.get("exit_code")) is not int:
        raise ValueError("Terminal exit code must be an integer")
    if len(sessions) != 1 or terminal.get("session_id") not in sessions:
        raise ValueError("Missing or inconsistent session identity")
    if terminal.get("exit_code") != returncode:
        raise ValueError("Terminal exit code disagrees with process")
    if terminal["status"] == "completed" and (returncode != 0 or terminal.get("error") is not None):
        raise ValueError("Completed terminal contradicts its error or exit status")
    billed = terminal.get("usage")
    billed = billed if isinstance(billed, dict) else {}
    fields = ("input_tokens", "output_tokens", "total_tokens", "model_calls")
    known = all(type(billed.get(key)) is int and billed[key] >= 0 for key in fields)
    known = known and billed["total_tokens"] == billed["input_tokens"] + billed["output_tokens"]
    starts = sum(row.get("event_type") == "chat.llm_call_start" for row in records)
    if known and billed["model_calls"] < starts:
        known = False
    if terminal["status"] != "completed":
        known = False  # Failed framework counters are not a verified provider bill.
    usage = UsageStats(usage_unknown=not known, missing_usage_calls=0 if known else max(starts, 1))
    for source, target in zip(fields, ("prompt_tokens", "completion_tokens", "total_tokens", "llm_calls"), strict=True):
        if type(billed.get(source)) is int and billed[source] >= 0:
            setattr(usage, target, billed[source])
    if not known:
        _, recovered = partial_response(stdout, request_id)
        for source, target in zip(
            fields, ("prompt_tokens", "completion_tokens", "total_tokens", "llm_calls"), strict=True
        ):
            if type(billed.get(source)) is not int or billed[source] < 0:
                setattr(usage, target, getattr(recovered, target))
        usage.llm_calls = max(usage.llm_calls, recovered.llm_calls)
    return terminal, records, usage


def partial_response(stdout, request_id):
    """Retain only a valid protocol prefix and received usage after interruption.

    An interrupted/invalid stream is always usage_unknown, even if completed
    calls supplied some tokens. A cumulative summary replaces per-call sums.
    """
    records, session = [], None
    for line in stdout.splitlines():
        try:
            row = load_json_strict(line)
        except ValueError:
            break
        if not isinstance(row, dict) or row.get("schema_version") != "0.1" or row.get("request_id") != request_id:
            break
        sequence = row.get("sequence")
        if type(sequence) is not int or sequence != len(records) or row.get("type") not in {"event", "result"}:
            break
        sid = row.get("session_id")
        if sid is not None:
            if session is not None and sid != session:
                break
            session = sid
        records.append(row)
    calls, summary, starts = [], None, 0
    fields = ("input_tokens", "output_tokens", "total_tokens")

    def valid(value):
        return (
            isinstance(value, dict)
            and all(type(value.get(key)) is int and value[key] >= 0 for key in fields)
            and value["total_tokens"] == value["input_tokens"] + value["output_tokens"]
        )

    for row in records:
        kind, payload = row.get("event_type"), row.get("payload") or {}
        if not isinstance(payload, dict):
            continue
        starts += kind == "chat.llm_call_start"
        if kind == "chat.usage_metadata":
            metadata = payload.get("metadata") or {}
            billed = metadata.get("usage_metadata") if isinstance(metadata, dict) else None
            if valid(billed):
                calls.append(billed)
        cumulative = (
            row.get("usage")
            if row.get("type") == "result"
            else payload.get("usage")
            if kind == "chat.usage_summary"
            else None
        )
        if valid(cumulative):
            summary = cumulative
    values = summary if summary is not None else {key: sum(call[key] for call in calls) for key in fields}
    reported_calls = values.get("model_calls", 0)
    count = max(starts, len(calls), reported_calls if type(reported_calls) is int else 0)
    usage = UsageStats(
        prompt_tokens=values["input_tokens"],
        completion_tokens=values["output_tokens"],
        total_tokens=values["total_tokens"],
        llm_calls=count,
        missing_usage_calls=max(1, starts - len(calls)),
        usage_unknown=True,
    )
    return records, usage


def _validate_tool_policy(tools, workspace_task, profile):
    if workspace_task:
        if profile not in (None, "native") or tools != frozenset(WORKSPACE_TOOLS):
            raise ValueError("Invalid JiuwenSwarm workspace tool policy")
    elif not tools <= {"read_file", "write_file", "list_files"}:
        raise ValueError("Only native file tools are supported by this prototype")


class JiuwenSwarmAdapter(HarnessTaskRunner):
    """Single-Agent Target with explicitly selected candidate Skills and file tools."""

    name = "jiuwenswarm"

    @staticmethod
    def core_source(source):
        return source.parent / "agent-core"

    async def verify_runtime_sources(self, source, deadline):
        for upstream, pin, resources in (
            (source, SWARM_PIN, ["pyproject.toml", "jiuwenswarm", "gateway"]),
            (self.core_source(source), CORE_PIN, ["pyproject.toml", "openjiuwen"]),
        ):
            timeout = deadline - perf_counter()
            if timeout <= 0:
                raise TimeoutError("JiuwenSwarm source preflight deadline exceeded")
            await verify_source(upstream, pin, resources, timeout=timeout)

    def __init__(
        self,
        llm_config,
        *,
        source_dir=None,
        python_executable=None,
        max_turns=3,
        timeout=160,
        allowed_tools=("read_file",),
        workspace_task=False,
        workspace_mode=None,
        workspace_transport="cli",
        native_harness=False,
        runs_root=None,
        agent_id="corsi_target",
        run_timeout=None,
        preflight_timeout=60,
        container_image=None,
        model_only_network=False,
        trusted_model_gateway=False,
        upstream_stream=False,
        max_calls=None,
        gateway_reasoning_effort=None,
        prompt_profile=None,
        runtime_identity=None,
        frozen_prompt_profile_identity=None,
    ):
        validate_execution_options(llm_config, max_turns, timeout)
        validate_model_options(llm_config)
        if run_timeout is not None:
            validate_execution_options(llm_config, max_turns, run_timeout)
        self.llm_config = deepcopy(dict(llm_config))
        self.source_dir = Path(source_dir) if source_dir is not None else None
        self.python_executable = str(python_executable or sys.executable)
        self.max_turns = max_turns
        self.timeout = timeout
        self.allowed_tools = frozenset(allowed_tools)
        self.workspace_task = workspace_task
        if workspace_mode not in (None, "normal", "code"):
            raise ValueError("Unknown Jiuwen workspace_mode")
        if workspace_transport not in ("cli", "agentos"):
            raise ValueError("Unknown Jiuwen workspace transport")
        if workspace_mode == "normal" and workspace_transport != "agentos":
            raise ValueError("Jiuwen standalone normal requires workspace_transport=agentos")
        # The controller forwards the mode to the Broker. Only the inner runner
        # has a mounted checkout and can enable the workspace tool policy.
        if workspace_transport == "agentos" and workspace_mode is None:
            raise ValueError("Jiuwen AgentOS requires an explicit workspace_mode")
        if native_harness and workspace_transport != "agentos":
            raise ValueError("Native Harness requires AgentOS source execution")
        if workspace_mode is not None and not (container_image or workspace_task):
            raise ValueError("Jiuwen workspace options require a repository Task or Broker image")
        self.workspace_mode = workspace_mode
        self.workspace_transport = workspace_transport
        self.native_harness = native_harness
        self.prompt_profile = validate_profile(prompt_profile)
        if runtime_identity is not None or container_image:
            from corsi.harness.jiuwenswarm import release_identity

            expected = release_identity()
            if runtime_identity is not None and runtime_identity != expected:
                raise ValueError("Frozen JiuwenSwarm runtime identity changed")
            runtime_identity = expected
        self.runtime_identity = runtime_identity
        self._profile_identity = prompt_profile_identity(self.prompt_profile)
        if frozen_prompt_profile_identity is not None:
            from corsi.harness.jiuwenswarm import _validate_prompt_profile_identity

            _validate_prompt_profile_identity(self.prompt_profile, frozen_prompt_profile_identity)
        if self.prompt_profile == "qa_skill_v1" and self.allowed_tools != {"read_file"}:
            raise ValueError("The Skill prompt profile requires only read_file")
        if self.prompt_profile == "qa_text_v1" and self.allowed_tools:
            raise ValueError("The text prompt profile requires an empty tool policy")
        _validate_tool_policy(self.allowed_tools, self.workspace_task, self.prompt_profile)
        self.runs_root = Path(runs_root) if runs_root is not None else None
        self.agent_id = agent_id
        validate_execution_options(llm_config, max_turns, preflight_timeout)
        self.preflight_timeout = preflight_timeout
        self.run_timeout = run_timeout
        self.container_image = container_image
        self.model_only_network = model_only_network
        self.trusted_model_gateway = trusted_model_gateway
        self.upstream_stream = upstream_stream
        self.max_calls = max_calls
        self.gateway_reasoning_effort = gateway_reasoning_effort
        if container_image is not None and (not isinstance(container_image, str) or not container_image):
            raise ValueError("Task container image must be non-empty")
        if any(not isinstance(value, bool) for value in (model_only_network, trusted_model_gateway, upstream_stream)):
            raise ValueError("Task transport options must be boolean")
        if container_image and not (model_only_network and trusted_model_gateway):
            raise ValueError("Jiuwen Task container requires the trusted model-only gateway")
        transport_enabled = model_only_network or trusted_model_gateway or upstream_stream
        gateway_configured = max_calls is not None or gateway_reasoning_effort is not None
        if not container_image and (transport_enabled or gateway_configured):
            raise ValueError("Jiuwen transport options require a Task container")
        if max_calls is not None and (type(max_calls) is not int or max_calls <= 0):
            raise ValueError("max_calls must be a positive integer")
        if gateway_reasoning_effort is not None and gateway_reasoning_effort not in (
            "none",
            "minimal",
            "low",
            "medium",
            "high",
            "xhigh",
        ):
            raise ValueError("Unsupported gateway reasoning effort")

    @property
    def profile_identity(self):
        return deepcopy(self._profile_identity)

    async def arun_task(self, materialized_dir, task_prompt, working_dir, ctx=None):
        # Freeze one call before its first await; defaults may change for later calls.
        execution = deepcopy(
            {
                "llm_config": self.llm_config,
                "source_dir": self.source_dir,
                "python_executable": self.python_executable,
                "max_turns": self.max_turns,
                "timeout": self.timeout,
                "allowed_tools": self.allowed_tools,
                "workspace_task": self.workspace_task,
                "workspace_mode": self.workspace_mode,
                "workspace_transport": self.workspace_transport,
                "native_harness": self.native_harness,
                "runs_root": self.runs_root,
                "agent_id": self.agent_id,
                "run_timeout": self.run_timeout,
                "preflight_timeout": self.preflight_timeout,
                "container_image": self.container_image,
                "broker_options": getattr(self, "broker_options", {}),
                "model_only_network": self.model_only_network,
                "trusted_model_gateway": self.trusted_model_gateway,
                "upstream_stream": self.upstream_stream,
                "max_calls": self.max_calls,
                "gateway_reasoning_effort": self.gateway_reasoning_effort,
                "prompt_profile": self.prompt_profile,
                "runtime_identity": self.runtime_identity,
            }
        )

        async def run_host(resources, question, working, context):
            return await self._run_host(execution, resources, question, working, context)

        adapter = SimpleNamespace(name=self.name, **execution)
        return await dispatch_task(adapter, materialized_dir, task_prompt, working_dir, ctx, host=run_host)

    async def _run_host(self, execution, materialized_dir, task_prompt, working_dir, ctx):
        usage, run = UsageStats(), None
        run_root, request_id = None, None
        records, answer, error = [], "", None
        profile_audit = None
        started = perf_counter()
        deadline = started + execution["timeout"]
        context_deadline = (ctx or {}).get("deadline", os.environ.get("CORSI_EXECUTION_DEADLINE"))
        if context_deadline is not None:
            deadline = min(deadline, started + float(context_deadline) - time())

        def remaining():
            value = deadline - perf_counter()
            if value <= 0:
                raise TimeoutError("Jiuwen Task deadline exceeded")
            return value

        secrets = [execution["llm_config"].get(key) for key in ("api_key", "base_url", "model_name")]

        def steps():
            result = [{"type": "upstream_record", "agent_id": execution["agent_id"], "record": row} for row in records]
            if run is not None:
                result.insert(
                    0,
                    {
                        "type": "process_lifecycle",
                        "agent_id": execution["agent_id"],
                        "record": {},
                        "lifecycle": run.state,
                    },
                )
            if profile_audit is not None:
                result.append(
                    {
                        "type": "effective_prompt_audit",
                        "origin": "corsi",
                        "profile": execution["prompt_profile"],
                        "profile_identity": self.profile_identity,
                        "audit": profile_audit,
                    }
                )
            return redact(result, secrets)

        try:
            validate_execution_options(execution["llm_config"], execution["max_turns"], execution["timeout"])
            validate_model_options(execution["llm_config"])
            if execution["run_timeout"] is not None:
                validate_execution_options(execution["llm_config"], execution["max_turns"], execution["run_timeout"])
            _validate_tool_policy(execution["allowed_tools"], execution["workspace_task"], execution["prompt_profile"])
            candidate = checked_directory(materialized_dir)
            working = Path(working_dir).resolve(strict=True)
            if not candidate.is_dir() or not working.is_dir():
                raise ValueError("Candidate and task workspace must be directories")
            if candidate == working or candidate in working.parents or working in candidate.parents:
                raise ValueError("Candidate and task workspace must be separate trees")
            if not isinstance(task_prompt, str) or not task_prompt.strip():
                raise ValueError("Task prompt must be non-empty")
            if any(path.is_symlink() for path in candidate.rglob("*")):
                raise ValueError("Candidate symlinks are unsupported")
            required = ["config/config.yaml"]
            if execution["prompt_profile"]:
                required.append("agent.yaml")
            for relative in required:
                if not (candidate / relative).is_file():
                    raise ValueError(f"Missing candidate resource: {relative}")
            for key in ("api_key", "base_url", "model_name"):
                if not execution["llm_config"].get(key):
                    raise ValueError(f"Missing model configuration: {key}")
            validate_execution_options(execution["llm_config"], execution["max_turns"], execution["preflight_timeout"])
            preflight_deadline = min(deadline, perf_counter() + execution["preflight_timeout"])
            if execution["source_dir"] is None:
                raise ValueError("Process Jiuwen Task requires source_dir")
            source = execution["source_dir"].resolve(strict=True)
            await self.verify_runtime_sources(source, preflight_deadline)
            tools, skills = load_agent_resources(candidate, execution["allowed_tools"])
            team_run = (candidate / "team.yaml").is_file()
            if team_run:
                from corsi.harness.jiuwenswarm.team_policy import load_team

                load_team(candidate)
            if execution["prompt_profile"] == "qa_text_v1" and (tools or skills):
                raise ValueError("The text prompt profile requires no selected tools or Skills")
            template = yaml.safe_load((source / "jiuwenswarm/resources/config.yaml").read_text(encoding="utf-8"))
            patch = yaml.safe_load((candidate / "config/config.yaml").read_text(encoding="utf-8"))
            config = merge_config(template, patch)
            if execution["prompt_profile"]:
                if config.get("preferred_language") != "en":
                    raise ValueError("The text prompt profile requires preferred_language=en")
                config["react"].setdefault("context_engine_config", {})["enable_reload"] = False
                config["memory"].setdefault("forbidden_memory_definition", {})["enabled"] = True
            # Use the native run budget instead of silently imposing a shorter
            # 90s request / 80s first-token limit on slow reasoning models.
            model_timeout = min(
                remaining(),
                execution["run_timeout"] if execution["run_timeout"] is not None else max(1, execution["timeout"] - 20),
            )
            config["models"] = {
                "defaults": [
                    {
                        "model_id": "corsi_target",
                        "is_default": True,
                        "model_client_config": {
                            "api_key": "${CORSI_JIUWEN_KEY}",
                            "api_base": "${CORSI_JIUWEN_BASE}",
                            "model_name": "${CORSI_JIUWEN_MODEL}",
                            "client_provider": "OpenAI",
                            "timeout": model_timeout,
                            "stream_first_chunk_timeout": model_timeout * 0.9,
                            "stream_idle_timeout": model_timeout * 0.8,
                            "verify_ssl": True,
                        },
                        "model_config_obj": {"max_tokens": execution["llm_config"].get("max_tokens", 1024)},
                    }
                ]
            }
            # CO-RSI owns evolution; keep upstream learning/memory out of this isolated Target.
            config["rsi"]["enabled"] = False
            config["symphony"]["enabled"] = False
            config["symphony"]["evolution"]["flow"]["enabled"] = False
            config["react"]["evolution"]["skill_evolution"] = False
            config["react"]["enable_read_image_multimodal"] = False
            config["react"]["ttse"].update(enabled=False, evolve_enabled=False, dream_enabled=False)
            config["memory"]["engine"] = "none"
            config["task_memory"]["enabled"] = False
            config["modes"]["agent"]["memory"]["enabled"] = False
            config["auto_recap"]["enabled"] = False
            runtime_parent = execution["runs_root"].resolve() if execution["runs_root"] is not None else working
            if runtime_parent == candidate or candidate in runtime_parent.parents:
                raise ValueError("Runtime logs cannot be written inside the candidate")
            runtime_parent.mkdir(parents=True, exist_ok=True)
            run_root = runtime_parent / f"jw_{uuid.uuid4().hex[:8]}"
            data = run_root / "d"
            (data / "config").mkdir(parents=True)
            (run_root / "logs").mkdir()
            for name in skills:
                shutil.copytree(candidate / "skills" / name, data / "agent/workspace/skills" / name)
            request_id = uuid.uuid4().hex
            from corsi.harness.jiuwenswarm import validate_agent

            selection_path = candidate / AGENT_DECLARATION
            selection = validate_agent(selection_path.read_bytes()) if selection_path.is_file() else {}
            instructions = (candidate / system_prompt_path(selection)).read_text(encoding="utf-8")
            if team_run:
                from corsi.harness.jiuwenswarm.team_policy import bind_team_runtime, load_team

                bind_team_runtime(config, load_team(candidate), instructions)
            (data / "config/config.yaml").write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")
            profile_env = deploy_profile(
                data,
                profile=execution["prompt_profile"],
                instructions=instructions,
                public_input=task_prompt,
                agent_id=execution["agent_id"],
                tools=tools,
            )
            request = {
                "schema_version": "0.1",
                "type": "run",
                "request_id": request_id,
                "input": task_prompt,
                "mode": WORKSPACE_MODE if execution["workspace_task"] else "agent.work.normal",
                "skills": skills,
                "mcp": [],
                "agent": {
                    "name": execution["agent_id"],
                    "instructions": instructions,
                    "tools": tools,
                    "skills": skills,
                    "max_iterations": execution["max_turns"],
                },
                "permissions": {"tools": {name: "allow" for name in tools}},
                "workspace": {"cwd": str(working), "project_dir": str(working)},
                "timeout_seconds": min(
                    remaining(),
                    execution["run_timeout"]
                    if execution["run_timeout"] is not None
                    else max(1, execution["timeout"] - 20),
                ),
                "max_turns": execution["max_turns"],
            }
            env = os.environ.copy()
            entry_args = ["--run-json", "-"]
            if execution["workspace_task"] and execution["workspace_transport"] == "agentos":
                # Runtime chat.send uses the checkout, native tools and session mode.
                # A run_permissions override would force the Process CLI approval rail.
                request.pop("permissions")
                request.pop("agent")
                request["workspace"]["trusted_dirs"] = [str(working)]
                request["mode"] = "normal" if execution["workspace_mode"] == "normal" else "agent.code.normal"
                if execution["native_harness"]:
                    if skills or not hasattr(self, "artifact_tree"):
                        raise ValueError("Native Harness requires a source artifact without peripheral Skills")
                    request["native_harness"] = True
                    # Jiuwen accepts 1..1000 turns. Omit the deadline-only
                    # sentinel so the native runtime handles its own limits.
                    if execution["max_turns"] == 2**31 - 1:
                        request.pop("max_turns")
                else:
                    request["system_prompt"] = instructions
                env["JIUWENSWARM_EVAL_SKIP_PROCESS_HISTORY"] = "1"
                entry_args = ["--workspace-agentos"]
            env.pop("CORSI_JIUWEN_SOURCE_ARTIFACT", None)
            if getattr(self, "artifact_tree", None) is not None:
                env["CORSI_JIUWEN_SOURCE_ARTIFACT"] = "verified"
            for key in (MANIFEST_ENV, AUDIT_ENV):
                env.pop(key, None)
            env.update(
                JIUWENSWARM_DATA_DIR=str(data),
                JIUWENSWARM_CONFIG_DIR=str(data / "config"),
                JIUWENSWARM_HOME=str(run_root),
                CORSI_JIUWEN_LOG_DIR=str(run_root / "logs"),
                OPENJIUWEN_RUNTIME_LOG_DIR=str(run_root / "logs"),
                OPENJIUWEN_RUNTIME_LOG_FILE=str(run_root / "logs/runtime.log"),
                CORSI_JIUWEN_SOURCE=str(source),
                CORSI_CORE_SOURCE=str(self.core_source(source)),
                PYTHONPATH=str(source),
                PYTHONUTF8="1",
                PYTHONIOENCODING="utf-8",
                CORSI_JIUWEN_KEY=execution["llm_config"]["api_key"],
                CORSI_JIUWEN_BASE=execution["llm_config"]["base_url"],
                CORSI_JIUWEN_MODEL=execution["llm_config"]["model_name"],
            )
            env.update(profile_env)
            env.pop("CORSI_JIUWEN_COMPACT_OBSERVATIONS", None)
            if (ctx or {}).get("compact_observations") is True:
                env["CORSI_JIUWEN_COMPACT_OBSERVATIONS"] = "1"
            run = ProcessRun()
            if team_run:
                command = [execution["python_executable"], "-B", str(TEAM_ENTRY)]
                payload = {
                    "request_id": request_id,
                    "input": task_prompt,
                    "cwd": str(working),
                    "project_dir": str(working),
                    "timeout_seconds": request["timeout_seconds"],
                    "max_turns": execution["max_turns"],
                }
            else:
                command = [execution["python_executable"], "-B", str(ENTRY), *entry_args]
                payload = request
            stdout, stderr = await run.execute(
                command,
                json.dumps(payload).encode(),
                cwd=run_root,
                env=env,
                timeout=remaining(),
                output_limit=4 * 1024 * 1024,
                fail_on_output_limit=True,
            )
            if getattr(run, "stdout_truncated", False) or getattr(run, "stderr_truncated", False):
                raise RuntimeError("AgentOutputLimitExceeded: protocol or stderr exceeded 4 MiB")
            if run.cleanup_error:
                raise RuntimeError(f"Process cleanup failed: {run.cleanup_error}")
            text = stdout.decode("utf-8", errors="replace")
            try:
                result, records, usage = parse_response(text, run.process.returncode, request_id)
            except (ValueError, TypeError) as error:
                raise RuntimeError(
                    f"Invalid upstream response: {error}; " + stderr.decode(errors="replace")[-4000:]
                ) from error
            error = (
                None
                if result.get("status") == "completed" and run.process.returncode == 0
                else json.dumps(result.get("error") or result.get("status"))
            )
            answer = final_answer(records)
        except asyncio.CancelledError as cancelled:
            if run is not None and run.process is not None:
                records, usage = partial_response(run.stdout.decode("utf-8", errors="replace"), request_id)
            answer = final_answer(records)
            usage.usage_unknown = True
            error = "CancelledError: caller cancelled the run"
            cancelled.target_result = (redact(answer, secrets), steps(), usage, error)
            raise
        except Exception as exception:
            if run is not None and run.process is not None:
                records, usage = partial_response(run.stdout.decode("utf-8", errors="replace"), request_id)
                answer = final_answer(records)
            error = f"{type(exception).__name__}: {str(exception) or 'process deadline exceeded'}"
        finally:
            usage.latency_ms = round((perf_counter() - started) * 1000, 3)
            if run_root is not None and run_root.is_dir():
                if execution["prompt_profile"]:
                    audit_path = run_root / "d/config/corsi_effective_prompt_audit.json"
                    if audit_path.is_file():
                        try:
                            profile_audit = load_json_strict(audit_path.read_text(encoding="utf-8"))
                            if profile_audit.get("failures") or not profile_audit.get("records"):
                                error = "PromptAuditError: required profile was rejected or never applied"
                        except (OSError, ValueError) as exception:
                            error = f"PromptAuditError: {type(exception).__name__}"
                    elif run is not None and run.process is not None and error is None:
                        error = "PromptAuditError: required effective prompt audit is missing"
                audit = {
                    "request_id": request_id,
                    "output": answer,
                    "error": error,
                    "usage": asdict(usage),
                    "lifecycle": run.state if run else None,
                    "records": records,
                }
                try:
                    write_json_atomic(run_root / "adapter_result.json", redact(audit, secrets))
                    if run is not None:
                        (run_root / "protocol.jsonl").write_text(
                            redact(run.stdout.decode("utf-8", errors="replace"), secrets),
                            encoding="utf-8",
                        )
                        (run_root / "stderr.txt").write_text(
                            redact(run.stderr.decode("utf-8", errors="replace"), secrets),
                            encoding="utf-8",
                        )
                except OSError as exception:
                    error = f"AuditWriteError: {type(exception).__name__}"
        return redact(answer, secrets), steps(), usage, redact(error, secrets)


class JiuwenSwarmSourceAdapter(SourceArtifactTarget, JiuwenSwarmAdapter):
    name = "jiuwenswarm-source"
    core_file = CORE_FILE
    candidate_artifact = staticmethod(candidate_artifact)
    materialize_peripherals = staticmethod(materialize_benchmark)

    def __init__(self, llm_config, *, source_build_identity, source_resources="text", **options):
        from corsi.harness.jiuwenswarm.source import NATIVE_LAYOUTS, resource_components

        resource_components(source_resources, source_identity=source_build_identity)
        self.source_resources = source_resources
        layout = source_build_identity.get("source_layout")
        if isinstance(layout, str) and layout in NATIVE_LAYOUTS:
            options["native_harness"] = True
        if source_resources == "joint":
            options.update(prompt_profile="qa_skill_v1", allowed_tools=("read_file",))
        if source_build_identity.get("task_image") != options.get("container_image"):
            raise ValueError("Frozen JiuwenSwarm source Task image differs from its build identity")
        super().__init__(llm_config, source_build_identity=source_build_identity, **options)

    async def build_legacy_candidate(self, root, timeout):
        if "source_layout" not in self.source_build_identity:
            return await super().build_legacy_candidate(root, timeout)
        from corsi.harness.components import resource_files
        from corsi.harness.jiuwenswarm.source import candidate_source_paths

        paths, _ = candidate_source_paths(
            resource_files(root),
            self.source_build_identity,
            self.source_resources,
        )
        content = {path: (root / path).read_bytes() for path in sorted(paths)}
        artifact = await self.candidate_artifact(
            Path(self.source_environment),
            self.source_build_identity,
            content,
            timeout,
        )
        return artifact, tuple(content)

    def prepare_peripherals(self, root, destination, source_paths):
        from shutil import copyfile

        from corsi.harness.components import resource_files

        from .source import SWEBENCH_SOURCE_PROFILE

        if self.source_resources == "text":
            return super().prepare_peripherals(root, destination, source_paths)
        destination = self.materialize_peripherals(destination)
        for path in sorted(set(resource_files(root)) - set(source_paths) - {"components.yaml"}):
            target = destination / path
            target.parent.mkdir(parents=True, exist_ok=True)
            copyfile(root / path, target)
        tools, skills = load_agent_resources(destination, ("read_file",))
        # Derive selection from the edited candidate, including newly created Skills.
        (destination / AGENT_DECLARATION).write_text(
            yaml.safe_dump(
                dict(
                    mode=WORKSPACE_MODE if self.source_resources == SWEBENCH_SOURCE_PROFILE else "agent.work.normal",
                    tools=tools,
                    skills=skills,
                )
            ),
            encoding="utf-8",
        )
        return destination

    async def arun_task(self, materialized_dir, task_prompt, working_dir, ctx=None):
        from corsi.harness.jiuwenswarm.source import SWEBENCH_SOURCE_PROFILE

        workspace = (ctx or {}).get("repository_workspace")
        if self.native_harness and workspace is None:
            raise ValueError("Native Jiuwen Harness requires a repository workspace")
        if self.source_resources == SWEBENCH_SOURCE_PROFILE and workspace is None:
            raise ValueError("The swebench_source JiuwenSwarm profile requires a repository workspace")
        return await super().arun_task(materialized_dir, task_prompt, working_dir, ctx)
