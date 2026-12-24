# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic ACP/command-backed Agent Workers parameterized by Harness registry."""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from corsi.adapters.shared.mcp_services import WorkerHistoryMCP
from corsi.adapters.worker.workspace.staging import edit_scoped
from corsi.contracts.acp import McpServerSpec
from corsi.harness.registry import harness, resolve
from corsi.harness.transport import build_acp_spawn_spec, create_transport
from corsi.substrate.acp import AllowAllPermissionHandler
from corsi.substrate.metering.external_usage import UsageStats


class CandidateWorkerError(RuntimeError):
    """Raised when an isolated candidate Worker run fails."""

    recoverable = True


def _build_acp_worker_kwargs(llm_config, options):
    llm = dict(llm_config or {})
    if "timeout" in options and options["timeout"] is not None:
        llm.setdefault("timeout", options["timeout"])
    allowed = (
        "adapter_command",
        "candidate_binary",
        "home_dir",
        "run_dir",
        "max_turns",
        "inherit_env",
        "worker_label",
        "gateway_url",
    )
    kwargs = {key: options[key] for key in allowed if key in options}
    if "acp_command" in options and "adapter_command" not in kwargs and options["acp_command"] is not None:
        kwargs["adapter_command"] = tuple(options["acp_command"])
    return llm, kwargs


class ACPWorker:
    """ACP-backed Worker exposing ask/edit contracts with ScopeGuard staging and WorkerHistoryMCP."""

    def __init__(
        self,
        backend: str,
        llm_config: Mapping[str, str] | None = None,
        *,
        adapter_command: Sequence[str] = (),
        candidate_binary: Path | None = None,
        home_dir: Path | None = None,
        run_dir: Path | None = None,
        max_turns: int | None = None,
        inherit_env: bool = False,
        worker_label: str | None = None,
        transport_kind: Literal["acp", "command"] = "acp",
        gateway_url: str | None = None,
    ) -> None:
        self.name = backend
        self.worker_label = worker_label or backend
        self.llm_config = dict(llm_config or {})
        self.adapter_command = tuple(adapter_command)
        self.candidate_binary = Path(candidate_binary) if candidate_binary is not None else None
        self.home_dir = Path(home_dir) if home_dir is not None else None
        self.run_dir = Path(run_dir) if run_dir is not None else None
        self.transport_kind = transport_kind
        self.gateway_url = gateway_url
        if max_turns is not None and (type(max_turns) is not int or max_turns < 1):
            raise ValueError("max_turns must be a positive integer")
        self.transport = create_transport(
            transport_kind,
            session_mode="stateless",
            max_turns=max_turns,
            inherit_env=inherit_env,
        )
        self.records: list[dict] = []

    def _record(self, operation: str) -> dict:
        record = dict(
            usage_role="worker",
            operation=operation,
            usage=UsageStats(usage_unknown=True),
            output="",
            error=None,
            execution_completed=False,
            committed=False,
            changed_paths=[],
            written_paths=[],
        )
        self.records.append(record)
        return record

    def _model_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        for src, dst in (
            ("api_key", "OPENAI_API_KEY"),
            ("base_url", "OPENAI_BASE_URL"),
            ("model_name", "OPENAI_MODEL"),
        ):
            if self.llm_config.get(src):
                env[dst] = str(self.llm_config[src])
        return env

    async def _invoke(self, stage: Path, prompt: str, record: dict, *, run_dir: Path | None = None) -> str:
        with ExitStack() as stack:
            if self.home_dir is not None:
                home = self.home_dir
            else:
                # Default HOME must stay outside stage so ScopeGuard never flags ACP config files.
                home = Path(stack.enter_context(TemporaryDirectory(prefix="corsi-acp-home-")))
            runtime_provider = None
            runtime_handle = None
            if self.gateway_url:
                from corsi.harness.runtime.jiuwenswarm import RemoteGatewayRuntimeProvider

                runtime_provider = RemoteGatewayRuntimeProvider(
                    self.gateway_url,
                    backend=self.name,
                    home_dir=home,
                    model_env=self._model_env() or None,
                    adapter_command=self.adapter_command,
                )
                runtime_handle = await runtime_provider.start(
                    working_dir=stage,
                    home_dir=home,
                    model_env=self._model_env() or None,
                    candidate_binary=self.candidate_binary,
                    adapter_command=self.adapter_command,
                )
                spawn_spec = runtime_handle.spawn_spec
            else:
                spawn_spec = build_acp_spawn_spec(
                    self.name,
                    home_dir=home,
                    model_env=self._model_env() or None,
                    candidate_binary=self.candidate_binary,
                    adapter_command=self.adapter_command,
                )
            mcp_specs: list[McpServerSpec] = []
            active_run_dir = run_dir or self.run_dir
            if active_run_dir is not None:
                history_mcp = WorkerHistoryMCP(active_run_dir)
                mcp_env = {k: os.environ[k] for k in ("PATH", "PYTHONPATH") if os.environ.get(k)}
                mcp_specs.append(
                    McpServerSpec(
                        name=history_mcp.server_name,
                        transport="stdio",
                        command=(
                            sys.executable,
                            "-m",
                            "corsi.adapters.shared.mcp_services",
                            "worker-history",
                            str(active_run_dir),
                        ),
                        env=mcp_env,
                    )
                )
            timeout_sec = self.llm_config.get("timeout")
            prompt_timeout = float(timeout_sec) if isinstance(timeout_sec, (int, float)) else None
            try:
                session = await self.transport.open_session(
                    spawn_spec,
                    cwd=stage,
                    mcp_servers=mcp_specs,
                    permission_handler=AllowAllPermissionHandler(),
                )
                try:
                    turn = await session.prompt(prompt, timeout_sec=prompt_timeout)
                finally:
                    await session.close()
            finally:
                if runtime_provider is not None and runtime_handle is not None:
                    await runtime_provider.stop(runtime_handle)
        usage = UsageStats(usage_unknown=True)
        if isinstance(turn.reported_usage, Mapping):
            inp = turn.reported_usage.get("input_tokens", turn.reported_usage.get("prompt_tokens"))
            out = turn.reported_usage.get("output_tokens", turn.reported_usage.get("completion_tokens"))
            raw_calls = turn.reported_usage.get("llm_calls", turn.reported_usage.get("model_calls"))
            raw_total = turn.reported_usage.get("total_tokens")
            if all(type(v) is int and v >= 0 for v in (inp, out)):
                total = raw_total if type(raw_total) is int and raw_total >= inp + out else inp + out
                has_calls = type(raw_calls) is int and raw_calls > 0
                usage = UsageStats(
                    llm_calls=raw_calls if has_calls else 0,
                    prompt_tokens=inp,
                    completion_tokens=out,
                    total_tokens=total,
                    usage_unknown=False,
                )
        error_msg = None if turn.stop_reason in ("end_turn", "max_turns") else f"ACP turn stopped: {turn.stop_reason}"
        record.update(
            output=turn.output_text,
            usage=usage,
            trace_events=[{"kind": ev.kind, "payload": dict(ev.payload)} for ev in turn.events],
            execution_completed=turn.stop_reason in ("end_turn", "max_turns"),
            error=error_msg,
        )
        if error_msg:
            if "CandidateWorkerError:" in error_msg:
                raise CandidateWorkerError(error_msg)
            raise RuntimeError(error_msg)
        return turn.output_text

    async def aask(self, prompt: str, *, run_dir: Path | None = None) -> str:
        """Run a standalone read-only ask turn through ACPTransport."""
        record = self._record("ask")
        with TemporaryDirectory(prefix=f"corsi-{self.name}-ask-") as temporary:
            return await self._invoke(Path(temporary), prompt, record, run_dir=run_dir)

    async def aedit(
        self,
        checkout_dir,
        instruction: str,
        scope,
        *,
        run_dir: Path | None = None,
        history_query=None,
    ):
        """Run a ScopeGuard-staged edit turn through ACPTransport and audit real diffs."""
        del history_query
        record = self._record("edit")
        return await edit_scoped(
            checkout_dir,
            instruction,
            scope,
            record,
            lambda stage, prompt: self._invoke(stage, prompt, record, run_dir=run_dir),
            lambda: [self.llm_config.get("api_key"), self.llm_config.get("base_url")],
        )


class AgentWorker:
    """Wrap a registered Harness task adapter for ask/edit operations."""

    def __init__(self, harness_adapter, *, worker_label="ACP", validator=None):
        self.harness = harness_adapter
        self.worker_label = worker_label
        if validator is not None:
            validator(harness_adapter)

    @classmethod
    def for_backend(cls, backend, llm_config, **options):
        """Construct an ACP/command-backed or adapter-backed Worker from Harness capabilities."""
        transport = options.pop("transport", None)
        if transport in ("acp", "command"):
            llm, acp_kwargs = _build_acp_worker_kwargs(llm_config, options)
            if backend == "codex" and options.get("allow_web_search"):
                raise ValueError("Codex Worker requires disabled web search")
            return ACPWorker(backend, llm, transport_kind=transport, **acp_kwargs)
        selected = harness(backend)
        if not selected.capabilities.supports_worker:
            raise ValueError(f"Harness {backend} does not provide a Worker")
        if selected.task == "corsi.adapters.target.agent:AgentTarget" and selected.transport in ("acp", "command"):
            if selected.worker_validator:
                if backend == "codex" and options.get("allow_web_search"):
                    raise ValueError("Codex Worker requires disabled web search")
            llm, acp_kwargs = _build_acp_worker_kwargs(llm_config, options)
            return ACPWorker(backend, llm, transport_kind=selected.transport, **acp_kwargs)
        adapter = resolve(selected.task)(llm_config, **options)
        validator = resolve(selected.worker_validator) if selected.worker_validator else None
        return cls(adapter, worker_label=selected.worker_label or backend, validator=validator)

    def __getattr__(self, name):
        return getattr(self.harness, name)
