# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real JiuwenSwarm Worker using native file tools and staged changes."""

import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter

import yaml

from corsi.adapters.worker.container import ContainerWorker
from corsi.adapters.worker.jiuwenswarm.prompts import (
    ASK_SYSTEM_PROMPT,
    EDIT_EXISTING_ONLY,
    EDIT_MAY_CREATE,
    EDIT_SYSTEM_PROMPT,
    EDIT_USER_PROMPT_SUFFIX,
)
from corsi.adapters.worker.workspace.staging import ScopeSpec, edit_existing
from corsi.harness.jiuwenswarm.runner import JiuwenSwarmAdapter, validate_model_options
from corsi.harness.request_options import validate_execution_options
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.telemetry.log_redaction import redact

# Compatibility export; shared staging does not depend on either Agent backend.
__all__ = ["JiuwenSwarmWorker", "JiuwenSwarmBrokerWorker", "ScopeSpec"]


JIUWEN_WORKER_IMAGE = "corsi-jiuwenswarm:latest"


def jiuwen_worker_execution(execution, *, local=False):
    if execution not in (None, "process", "broker", "container"):
        raise ValueError("JiuwenSwarm Worker execution must be broker or process")
    if execution is None:
        return "process" if local else "broker"
    return "broker" if execution == "container" else execution


def worker_reference(default, execution):
    """Select the process Worker when requested by the caller."""
    if jiuwen_worker_execution(execution) == "process":
        return "corsi.adapters.worker.jiuwenswarm:JiuwenSwarmWorker"
    return default


def normalize_worker_execution(config):
    """Apply the backend’s default execution mode, image and Worker profile."""
    declared = config.get("worker_execution")
    execution = jiuwen_worker_execution(
        declared,
        local=not config.get("container_image")
        and any(config.get(key) is not None for key in ("environment", "source_dir", "python_executable")),
    )
    config = dict(config, worker_execution=execution)
    broker_worker = execution == "broker"
    if broker_worker and declared is None:
        if config.get("container_image") is None:
            config["container_image"] = JIUWEN_WORKER_IMAGE
    if broker_worker and not config.get("container_image"):
        raise ValueError("JiuwenSwarm Broker Worker requires a container_image")
    if broker_worker and config.get("prompt_profile") not in (None, "native"):
        raise ValueError("JiuwenSwarm Worker requires its trusted native profile")
    if broker_worker and "prompt_profile_identity" in config:
        raise ValueError("Target prompt_profile_identity is not a Worker option")
    return config, broker_worker


class JiuwenSwarmWorker:
    """ask/edit prototype. Staging is not a substitute for A's ScopeGuard or OS isolation."""

    def __init__(self, llm_config, *, source_dir, python_executable=None, max_turns=7, timeout=220, allow_create=False):
        validate_execution_options(llm_config, max_turns, timeout)
        validate_model_options(llm_config)
        self.llm_config = dict(llm_config)
        self.source_dir = Path(source_dir)
        self.python_executable = python_executable
        self.max_turns = max_turns
        self.timeout = timeout
        self.records = []
        self.allow_create = allow_create

    def _secrets(self):
        return [self.llm_config.get(key) for key in ("api_key", "base_url", "model_name")]

    def _new_record(self, editing):
        record = {
            "usage_role": "worker",
            "operation": "edit" if editing else "ask",
            "output": "",
            "steps": [],
            "usage": UsageStats(),
            "raw_usage": {},
            "error": None,
            "execution_completed": False,
            "committed": False,
            "staged_changed_paths": [],
            "changed_paths": [],
            "written_paths": [],
        }
        self.records.append(record)
        return record

    def _record(self, output, steps, usage, error, record):
        terminal = next(
            (step["record"] for step in reversed(steps) if step["record"].get("type") == "result"),
            {},
        )
        record.update(
            output=redact(output, self._secrets()),
            steps=redact(steps, self._secrets()),
            usage=usage,
            raw_usage=redact(terminal.get("usage", {}), self._secrets()),
            error=redact(error, self._secrets()),
        )
        if error is not None:
            usage.usage_unknown = True

    async def invoke_task(self, prompt, stage=None):
        """Run a single invocation in the trusted Task container."""
        return await self._invoke(prompt, stage)

    async def _invoke(self, prompt, stage=None, record=None):
        editing = stage is not None
        if record is None:
            record = self._new_record(editing)
        started = perf_counter()
        try:
            with TemporaryDirectory(prefix="jww-") as temporary:
                root = Path(temporary)
                harness = root / "h"
                (harness / "prompts").mkdir(parents=True)
                (harness / "config").mkdir()
                tools = ["read_file", "write_file"] if editing else []
                (harness / "agent.yaml").write_text(
                    yaml.safe_dump({"mode": "agent.work.normal", "tools": tools, "skills": []}),
                    encoding="utf-8",
                )
                (harness / "config/config.yaml").write_text(
                    "preferred_language: en\nprogressive_tool_enabled: false\n", encoding="utf-8"
                )
                instructions = ASK_SYSTEM_PROMPT
                if editing:
                    instructions = EDIT_SYSTEM_PROMPT.format(
                        file_creation_guidance=EDIT_MAY_CREATE if self.allow_create else EDIT_EXISTING_ONLY,
                    )
                (harness / "prompts/system.md").write_text(instructions, encoding="utf-8")
                working = Path(stage) if editing else root / "w"
                working.mkdir(exist_ok=True)
                adapter = JiuwenSwarmAdapter(
                    self.llm_config,
                    source_dir=self.source_dir,
                    python_executable=self.python_executable,
                    max_turns=self.max_turns,
                    timeout=self.timeout,
                    allowed_tools=tools,
                    runs_root=root / "r",
                    agent_id="corsi_worker",
                )
                try:
                    output, steps, usage, error = await adapter.arun_task(harness, prompt, working)
                except asyncio.CancelledError:
                    # Recover available Target audit before its temporary directory disappears.
                    audit = {}
                    usage = UsageStats(usage_unknown=True, missing_usage_calls=1)
                    try:
                        files = list((root / "r").glob("*/adapter_result.json"))
                        if len(files) == 1:
                            audit = json.loads(files[0].read_text(encoding="utf-8"))
                            usage = UsageStats(**audit["usage"])
                    except (OSError, ValueError, TypeError, KeyError):
                        audit = {}
                    usage.usage_unknown = True
                    steps = [
                        {
                            "type": "process_lifecycle",
                            "agent_id": "corsi_worker",
                            "record": {},
                            "lifecycle": audit.get("lifecycle"),
                        }
                    ]
                    steps.extend(
                        {"type": "upstream_record", "agent_id": "corsi_worker", "record": row}
                        for row in audit.get("records", [])
                    )
                    self._record(
                        audit.get("output", ""),
                        steps,
                        usage,
                        "CancelledError: caller cancelled Worker",
                        record,
                    )
                    record["audit_recovered"] = bool(audit)
                    raise
                self._record(output, steps, usage, error, record)
                if error is not None:
                    raise RuntimeError(record["error"])
                record["execution_completed"] = True
                return record["output"]
        except asyncio.CancelledError:
            record.update(cancelled=True, error="CancelledError: caller cancelled Worker")
            record["usage"].usage_unknown = True
            raise
        except Exception as error:
            record["usage"].usage_unknown = True
            record["error"] = redact(f"{type(error).__name__}: {error}", self._secrets())
            raise RuntimeError(record["error"]) from None
        finally:
            record["usage"].latency_ms = round((perf_counter() - started) * 1000, 3)

    def ask(self, prompt):
        return asyncio.run(self.aask(prompt))

    async def aask(self, prompt):
        return await self._invoke(prompt)

    def edit(self, checkout_dir, instruction, scope):
        return asyncio.run(self.aedit(checkout_dir, instruction, scope))

    async def aedit(self, checkout_dir, instruction, scope):
        record = self._new_record(True)

        async def invoke(stage, prompt):
            return await self._invoke(
                prompt + EDIT_USER_PROMPT_SUFFIX.format(workspace=stage),
                stage,
                record=record,
            )

        return await edit_existing(checkout_dir, instruction, scope, record, invoke, self._secrets)


SurfaceSpec = ScopeSpec


class JiuwenSwarmBrokerWorker(ContainerWorker, JiuwenSwarmAdapter):
    worker_label = "JiuwenSwarm"

    def __init__(self, llm_config, **options):
        from corsi.harness.jiuwenswarm import release_identity

        options.setdefault("runtime_identity", release_identity())
        if any(options.get(key) is not None for key in ("source_dir", "python_executable")):
            raise ValueError("JiuwenSwarm Broker Worker uses its Task image, not host backend paths")
        if options.get("prompt_profile") not in (None, "native"):
            raise ValueError("JiuwenSwarm Worker requires its trusted native profile")
        super().__init__(llm_config, **options)
        if not self.container_image:
            raise ValueError("JiuwenSwarm Worker requires a Broker image")

    def _record(self, operation):
        record = super()._record(operation)
        record["supported_file_operations"] = ["read", "create", "modify"]
        return record


def execute_worker(payload, question, working, metadata, timeout):
    """Use a trusted Worker template; candidate files are workspace data only."""
    worker = JiuwenSwarmWorker(
        {key: value for key, value in payload["config"].items() if key != "reasoning_effort"},
        source_dir=metadata["source_dir"],
        python_executable=metadata["python_executable"],
        max_turns=payload["max_turns"],
        timeout=timeout,
        allow_create=True,
    )
    output = asyncio.run(worker.invoke_task(question, working if payload["worker_operation"] == "edit" else None))
    record = worker.records[-1]
    return dict(output=output, steps=record["steps"], usage=asdict(record["usage"]), error=record["error"])
