# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run a peripheral snapshot with the fixed official Codex runtime."""

import asyncio
import json
import sys
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from corsi.adapters.target.harness.dispatch import HarnessTaskRunner
from corsi.adapters.target.harness.source import SourceArtifactTarget
from corsi.harness.codex import materialize_benchmark, release_identity, validate_resources
from corsi.harness.codex.runtime.assembly import local_plugins, sdk_request, stage_resources
from corsi.harness.codex.source import CORE_FILE, SESSION_DIR
from corsi.harness.codex.source.build import candidate_artifact
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.process.supervision import ProcessRun
from corsi.substrate.telemetry.log_redaction import redact

_DEFAULT_IDENTITY = object()


class CodexAdapter(HarnessTaskRunner):
    name = "codex"

    def __init__(
        self,
        llm_config,
        *,
        timeout=300,
        container_image=None,
        model_only_network=False,
        trusted_model_gateway=False,
        upstream_stream=False,
        max_calls=11,
        allow_web_search=False,
        runtime_identity=_DEFAULT_IDENTITY,
        _isolated_task=False,
    ):
        from corsi.substrate.configuration import integer, number

        number(timeout, "timeout")
        integer(max_calls, "max_calls", 1)
        if not isinstance(allow_web_search, bool):
            raise ValueError("allow_web_search must be boolean")
        self.allow_web_search = allow_web_search
        if llm_config.get("model_api", "responses") != "responses":
            raise ValueError("Codex requires Responses")
        if container_image and not (model_only_network and trusted_model_gateway and upstream_stream):
            raise ValueError("Codex container requires trusted Responses streaming")
        self.llm_config = deepcopy(llm_config)
        self.timeout, self.container_image = timeout, container_image
        self.model_only_network, self.trusted_model_gateway = (
            model_only_network,
            trusted_model_gateway,
        )
        self.upstream_stream, self.max_calls = upstream_stream, max_calls
        self.runtime_identity = (
            release_identity() if runtime_identity is _DEFAULT_IDENTITY else deepcopy(runtime_identity)
        )
        self._isolated_task = _isolated_task

    async def run_host(self, materialized_dir, task_prompt, working_dir, ctx):
        return await self.arun_sdk(materialized_dir, task_prompt, working_dir)

    async def arun_sdk(self, materialized_dir, task_prompt, working_dir, *, source_artifact=None):
        if materialized_dir is not None:
            validate_resources(materialized_dir)
        if not isinstance(task_prompt, str) or not task_prompt.strip():
            raise ValueError("Task prompt must be nonempty")
        working = Path(working_dir).resolve(strict=True)
        secrets = [self.llm_config.get("api_key"), self.llm_config.get("base_url")]
        usage, events, started = UsageStats(), [], monotonic()
        process = None
        try:
            with TemporaryDirectory(prefix="corsi-codex-") as temp:
                private = Path(temp)
                home = private / "codex"
                home.mkdir()
                if materialized_dir is not None:
                    stage_resources(Path(materialized_dir), working, home)
                request, env = sdk_request(
                    private,
                    working,
                    task_prompt,
                    self.llm_config,
                    broker_owned=self._isolated_task,
                    allow_web_search=self.allow_web_search,
                    trust_project=materialized_dir is not None and self._isolated_task,
                )
                request["runtime_identity"] = self.runtime_identity
                if source_artifact is not None:
                    request["source_artifact"] = source_artifact
                if materialized_dir is not None:
                    request["local_plugins"] = local_plugins(home, working)
                process = ProcessRun()
                stdout, stderr = await process.execute(
                    [sys.executable, "-I", "-B", str(Path(__file__).parent / "runtime/run_agent.py")],
                    json.dumps(request).encode(),
                    cwd=working,
                    env=env,
                    timeout=self.timeout,
                    output_limit=16 * 1024 * 1024,
                    fail_on_output_limit=True,
                )
                events = [load_json_strict(line) for line in stdout.splitlines() if line.strip()]
                finals = [e for e in events if e.get("type") == "codex.completed"]
                if process.process.returncode or process.cleanup_error or len(finals) != 1:
                    raise RuntimeError(
                        "Codex process/terminal protocol failed: " + stderr.decode(errors="replace")[-1000:]
                    )
                final = finals[0]
                if final.get("status") != "completed" or not isinstance(final.get("output"), str):
                    raise RuntimeError(final.get("error") or "Codex did not finish")
                # Broker owns physical call count and token accounting.
                usage.usage_unknown = True
                steps = [dict(type="runtime_event", agent_id="codex", record=e) for e in events]
                return redact(final["output"], secrets), redact(steps, secrets), usage, None
        except Exception as error:
            usage.usage_unknown = True
            if process is not None:
                events = []
                for line in process.stdout.splitlines():
                    try:
                        events.append(load_json_strict(line))
                    except (ValueError, TypeError):
                        break
            message = f"{type(error).__name__}: {str(error) or 'Codex invocation did not complete'}"
            return (
                "",
                redact(
                    [dict(type="runtime_event", agent_id="codex", record=e) for e in events],
                    secrets,
                ),
                usage,
                redact(message, secrets),
            )
        finally:
            usage.latency_ms = round((monotonic() - started) * 1000, 3)


def validate_candidate(files, config):
    from corsi.harness.codex import REQUIRED_RESOURCES, validate_config, validate_layout

    validate_layout(files)
    for path in REQUIRED_RESOURCES:
        if path not in files:
            raise ValueError("Codex snapshot missing " + path)
    validate_config(files["config.toml"].content.decode("utf-8"))


class CodexSourceAdapter(SourceArtifactTarget, CodexAdapter):
    name = "codex-source"
    materialize_peripherals = staticmethod(materialize_benchmark)

    def __init__(self, llm_config, **options):
        super().__init__(llm_config, **options)
        if not self.container_image:
            raise ValueError("Codex source Target requires a Broker Task image")

    async def build_project(self, files, timeout):
        return await candidate_artifact(
            self.source_environment,
            self.source_build_identity,
            files,
            timeout=timeout,
            project=True,
        )

    async def build_legacy_candidate(self, root, timeout):
        sources = {
            path.relative_to(root).as_posix(): path.read_bytes()
            for path in (root / SESSION_DIR).rglob("*.rs")
            if path.is_file()
        }
        if CORE_FILE not in sources:
            raise ValueError("Codex source candidate must contain " + CORE_FILE)
        artifact = await candidate_artifact(
            self.source_environment,
            self.source_build_identity,
            sources,
            timeout=timeout,
            complete=(root / "AGENTS.md").is_file(),
        )
        return artifact, sources


def execute_sdk_task(options, question, source, working, artifact):
    adapter = CodexAdapter(
        options["config"],
        timeout=options["timeout"],
        max_calls=options["max_calls"],
        allow_web_search=options.get("allow_web_search", False),
        runtime_identity=options["runtime_identity"],
        _isolated_task=True,
    )
    answer, steps, usage, error = asyncio.run(
        adapter.arun_sdk(
            source,
            question,
            working,
            source_artifact=artifact,
        )
    )
    return dict(output=answer, steps=steps, usage=asdict(usage), error=error)
