# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Generic ACP/command-backed Agent Workers parameterized by Harness registry."""

from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

from corsi.adapters.shared.mcp_services import WorkerHistoryMCP
from corsi.adapters.worker.workspace.staging import edit_scoped
from corsi.contracts.acp import McpServerSpec
from corsi.harness.registry import HARNESSES, harness, resolve
from corsi.harness.transport import build_acp_spawn_spec, create_transport
from corsi.substrate.acp import AllowAllPermissionHandler
from corsi.substrate.metering.external_usage import UsageStats
from corsi.substrate.process.pythonpath import filtered_pythonpath_value


def _resolve_backend_key(backend: str) -> str:
    """Normalize legacy backend aliases onto their canonical Harness key."""
    return "jiuwenswarm" if backend == "workswarm" else backend


@dataclass(frozen=True)
class EditTurnResult:
    """Structured result returned by ``ACPWorker.aedit_staged`` / ``edit_staged``."""

    output_text: str
    stop_reason: str
    usage: UsageStats
    trace_events: tuple[dict[str, Any], ...] = ()
    native_session_id: str | None = None
    safe_to_resume: bool = True
    resumed: bool = False
    error: str | None = None
    dispatched: bool = True
    reported_usage: Mapping[str, Any] | None = None
    runtime_provider: str = "direct_cli"


class CandidateWorkerError(RuntimeError):
    """Raised when an isolated candidate Worker run fails."""

    recoverable = True


def _run_sync(coro):
    """Run an async coroutine synchronously, tolerating an active event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


class _SyncAgentBridge:
    """Synchronous ``ask``/``edit``/``run`` bridge for ``ctx.agent`` consumers."""

    def ask(self, prompt: str, **kwargs):
        """Synchronous bridge to ``aask()`` for ``ctx.agent`` consumers."""
        del kwargs
        return _run_sync(self.aask(prompt))

    def edit(self, workspace_dir, instruction: str, *, scope=None, **kwargs):
        """Synchronous bridge to ``aedit()`` for ``ctx.agent`` consumers."""
        ws_dir = getattr(workspace_dir, "path", workspace_dir)
        if scope is None:
            ws_scope = getattr(workspace_dir, "scope", None)
            scope = getattr(ws_scope, "spec", ws_scope)
        return _run_sync(self.aedit(ws_dir, instruction, scope, **kwargs))

    def edit_staged(self, workspace, prompt: str, **kwargs) -> EditTurnResult:
        """Synchronous bridge to ``aedit_staged()`` for staged workspace runners."""
        return _run_sync(self.aedit_staged(workspace, prompt, **kwargs))

    def run(self, task: str, *, workspace=None, scope=None, **kwargs):
        """Conform to ``contracts.interfaces.AgentWorker``."""
        if workspace is None:
            return self.ask(task, **kwargs)
        return self.edit(workspace, task, scope=scope, **kwargs)


def _build_acp_worker_kwargs(llm_config, options):
    llm = dict(llm_config or {})
    if "timeout" in options and options["timeout"] is not None:
        llm.setdefault("timeout", options["timeout"])
    allowed = (
        "adapter_command",
        "bin_dir",
        "candidate_binary",
        "home_dir",
        "run_dir",
        "max_turns",
        "inherit_env",
        "worker_label",
        "gateway_url",
        "session_mode",
        "mcp_servers",
        "sandbox",
    )
    kwargs = {key: options[key] for key in allowed if key in options}
    if "bin_dir" not in kwargs and (options.get("python_executable") or options.get("environment")):
        from corsi.harness.runtime.jiuwenswarm import resolve_managed_bin_dir

        derived_bin_dir = resolve_managed_bin_dir(
            python_executable=options.get("python_executable"),
            environment=options.get("environment"),
        )
        if derived_bin_dir is not None:
            kwargs["bin_dir"] = derived_bin_dir
    if "acp_command" in options and "adapter_command" not in kwargs and options["acp_command"] is not None:
        kwargs["adapter_command"] = tuple(options["acp_command"])
    return llm, kwargs


class ACPWorker(_SyncAgentBridge):
    """ACP-backed Worker exposing ask/edit/edit_staged contracts with MCP and session modes."""

    def __init__(
        self,
        backend: str,
        llm_config: Mapping[str, str] | None = None,
        *,
        adapter_command: Sequence[str] = (),
        bin_dir: Path | None = None,
        candidate_binary: Path | None = None,
        home_dir: Path | None = None,
        run_dir: Path | None = None,
        max_turns: int | None = None,
        inherit_env: bool = False,
        worker_label: str | None = None,
        transport_kind: Literal["acp", "command"] = "acp",
        gateway_url: str | None = None,
        session_mode: Literal["stateless", "continuous"] = "stateless",
        mcp_servers: Sequence[McpServerSpec] = (),
        sandbox: tuple[Any, str] | None = None,
    ) -> None:
        self.name = backend
        self.backend_key = _resolve_backend_key(backend)
        self.worker_label = worker_label or backend
        self.llm_config = dict(llm_config or {})
        self.adapter_command = tuple(adapter_command)
        self.bin_dir = Path(bin_dir) if bin_dir is not None else None
        self.candidate_binary = Path(candidate_binary) if candidate_binary is not None else None
        self.home_dir = Path(home_dir) if home_dir is not None else None
        self.run_dir = Path(run_dir) if run_dir is not None else None
        self.transport_kind = transport_kind
        self.gateway_url = gateway_url
        self.session_mode: Literal["stateless", "continuous"] = session_mode
        self.mcp_servers: tuple[McpServerSpec, ...] = tuple(mcp_servers)
        self.sandbox = sandbox
        if max_turns is not None and (type(max_turns) is not int or max_turns < 1):
            raise ValueError("max_turns must be a positive integer")
        self.transport = create_transport(
            transport_kind,
            session_mode=session_mode,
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
            native_session_id=None,
            safe_to_resume=True,
            resumed=False,
            dispatched=False,
            stop_reason="",
            runtime_provider="direct_cli",
            reported_usage=None,
        )
        self.records.append(record)
        return record

    def _model_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        extra_env = self.llm_config.get("extra_env")
        if isinstance(extra_env, Mapping):
            for key, value in extra_env.items():
                if value is not None:
                    env[str(key)] = str(value)
        for src, dst in (
            ("api_key", "OPENAI_API_KEY"),
            ("base_url", "OPENAI_BASE_URL"),
            ("model_name", "OPENAI_MODEL"),
        ):
            if self.llm_config.get(src):
                env[dst] = str(self.llm_config[src])
        pythonpath = self.llm_config.get("pythonpath")
        if pythonpath:
            env["PYTHONPATH"] = str(pythonpath)
        return env

    async def _prepare_runtime(self, stage: Path, home: Path, model_env: dict[str, str]):
        if self.gateway_url:
            from corsi.harness.runtime.jiuwenswarm import RemoteGatewayRuntimeProvider

            provider = RemoteGatewayRuntimeProvider(
                self.gateway_url,
                backend=self.backend_key,
                home_dir=home,
                model_env=model_env or None,
                adapter_command=self.adapter_command,
            )
            handle = await provider.start(
                working_dir=stage,
                home_dir=home,
                model_env=model_env or None,
                candidate_binary=self.candidate_binary,
                adapter_command=self.adapter_command,
            )
            return provider, handle, handle.spawn_spec, "remote_gateway"
        entry = HARNESSES.get(self.backend_key)
        provider_kind = entry.runtime_provider if entry is not None else "direct_cli"
        if provider_kind == "jiuwenswarm" and not self.adapter_command:
            from corsi.harness.runtime.jiuwenswarm import JiuwenSwarmRuntimeProvider

            provider = JiuwenSwarmRuntimeProvider(
                backend=self.backend_key,
                home_dir=home,
                model_env=model_env or None,
            )
            handle = await provider.start(
                working_dir=stage,
                bin_dir=self.bin_dir,
                home_dir=home,
                model_env=model_env or None,
                candidate_binary=self.candidate_binary,
                adapter_command=self.adapter_command,
            )
            return provider, handle, handle.spawn_spec, "jiuwenswarm"
        spawn_spec = build_acp_spawn_spec(
            self.backend_key,
            home_dir=home,
            model_env=model_env or None,
            candidate_binary=self.candidate_binary,
            adapter_command=self.adapter_command,
        )
        return None, None, spawn_spec, "direct_cli"

    def _collect_mcp_specs(
        self,
        *,
        run_dir: Path | None,
        extra_mcp_servers: Sequence[McpServerSpec],
    ) -> list[McpServerSpec]:
        mcp_specs: list[McpServerSpec] = list(self.mcp_servers)
        mcp_specs.extend(extra_mcp_servers)
        active_run_dir = run_dir or self.run_dir
        if active_run_dir is not None:
            history_mcp = WorkerHistoryMCP(active_run_dir)
            mcp_env = {}
            if os.environ.get("PATH"):
                mcp_env["PATH"] = os.environ["PATH"]
            filtered_pp = filtered_pythonpath_value()
            if filtered_pp:
                mcp_env["PYTHONPATH"] = filtered_pp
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
        return mcp_specs

    async def _invoke(
        self,
        stage: Path,
        prompt: str,
        record: dict,
        *,
        run_dir: Path | None = None,
        mcp_servers: Sequence[McpServerSpec] = (),
        sandbox: tuple[Any, str] | None = None,
        resume_session_id: str | None = None,
        previous_safe_to_resume: bool = True,
        timeout_sec: float | None = None,
        home_dir: Path | None = None,
        raise_on_error: bool = True,
    ) -> str:
        effective_sandbox = self.sandbox if sandbox is None else sandbox
        mcp_specs = self._collect_mcp_specs(run_dir=run_dir, extra_mcp_servers=mcp_servers)
        effective_timeout = timeout_sec if timeout_sec is not None else self.llm_config.get("timeout")
        prompt_timeout = float(effective_timeout) if isinstance(effective_timeout, (int, float)) else None
        model_env = self._model_env()
        with ExitStack() as stack:
            if home_dir is not None:
                home = Path(home_dir)
                home.mkdir(parents=True, exist_ok=True, mode=0o700)
            elif self.home_dir is not None:
                home = self.home_dir
            else:
                # Default HOME must stay outside stage so ScopeGuard never flags ACP config files.
                home = Path(stack.enter_context(TemporaryDirectory(prefix="corsi-acp-home-")))
            runtime_provider, runtime_handle, spawn_spec, provider_name = await self._prepare_runtime(
                stage, home, model_env
            )
            record["runtime_provider"] = provider_name
            session = None
            try:
                open_kwargs: dict[str, Any] = dict(
                    cwd=stage,
                    mcp_servers=mcp_specs,
                    permission_handler=AllowAllPermissionHandler(),
                )
                if effective_sandbox is not None:
                    open_kwargs["sandbox"] = effective_sandbox
                if resume_session_id is not None:
                    open_kwargs["resume_session_id"] = resume_session_id
                    if self.transport_kind == "acp":
                        open_kwargs["previous_safe_to_resume"] = previous_safe_to_resume
                session = await self.transport.open_session(spawn_spec, **open_kwargs)
                session_id = getattr(session, "session_id", None)
                record["native_session_id"] = session_id
                record["resumed"] = bool(resume_session_id)
                if (
                    self.session_mode == "continuous"
                    and resume_session_id
                    and session_id != resume_session_id
                ):
                    record["safe_to_resume"] = False
                    raise RuntimeError(
                        f"ACP peer did not resume session {resume_session_id!r} "
                        f"(got {session_id!r}; loadSession may be unsupported)"
                    )
                record["dispatched"] = True
                turn = await session.prompt(prompt, timeout_sec=prompt_timeout)
                record["safe_to_resume"] = bool(getattr(session, "safe_to_resume", True))
            except Exception as exc:
                record["safe_to_resume"] = False
                record["error"] = str(exc)
                if raise_on_error:
                    raise
                return ""
            except BaseException:
                record["safe_to_resume"] = False
                raise
            finally:
                if session is not None:
                    try:
                        await session.close()
                    except BaseException as close_exc:
                        if record.get("error") is None:
                            record["error"] = str(close_exc)
                if runtime_provider is not None and runtime_handle is not None:
                    await runtime_provider.stop(runtime_handle)
        usage = UsageStats(usage_unknown=True)
        reported_usage = turn.reported_usage if isinstance(turn.reported_usage, Mapping) else None
        if reported_usage is not None:
            inp = reported_usage.get("input_tokens", reported_usage.get("prompt_tokens"))
            out = reported_usage.get("output_tokens", reported_usage.get("completion_tokens"))
            raw_calls = reported_usage.get("llm_calls", reported_usage.get("model_calls"))
            raw_total = reported_usage.get("total_tokens")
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
            reported_usage=reported_usage,
            stop_reason=turn.stop_reason,
            trace_events=[{"kind": ev.kind, "payload": dict(ev.payload)} for ev in turn.events],
            execution_completed=turn.stop_reason in ("end_turn", "max_turns"),
            error=error_msg if error_msg is not None else record.get("error"),
        )
        if error_msg and raise_on_error:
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
    ):
        """Run a ScopeGuard-staged edit turn through ACPTransport and audit real diffs."""
        record = self._record("edit")
        return await edit_scoped(
            checkout_dir,
            instruction,
            scope,
            record,
            lambda stage, prompt: self._invoke(stage, prompt, record, run_dir=run_dir),
            lambda: [self.llm_config.get("api_key"), self.llm_config.get("base_url")],
        )

    async def aedit_staged(
        self,
        workspace: Path,
        prompt: str,
        *,
        state_dir: Path | None = None,
        mcp_servers: Sequence[McpServerSpec] = (),
        sandbox: tuple[Any, str] | None = None,
        resume_session_id: str | None = None,
        previous_safe_to_resume: bool = True,
        timeout_sec: float | None = None,
        run_dir: Path | None = None,
    ) -> EditTurnResult:
        """Run a turn directly inside a caller-staged workspace directory with sibling HOME."""
        record = self._record("edit_staged")
        home_dir = None
        if self.home_dir is None and state_dir is not None:
            home_dir = Path(state_dir) / "home"
            home_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        output = await self._invoke(
            Path(workspace).resolve(),
            prompt,
            record,
            run_dir=run_dir,
            mcp_servers=mcp_servers,
            sandbox=sandbox,
            resume_session_id=resume_session_id,
            previous_safe_to_resume=previous_safe_to_resume,
            timeout_sec=timeout_sec,
            home_dir=home_dir,
            raise_on_error=False,
        )
        return EditTurnResult(
            output_text=output,
            stop_reason=str(record.get("stop_reason") or ("error" if record.get("error") else "")),
            usage=record["usage"],
            trace_events=tuple(record.get("trace_events") or ()),
            native_session_id=record.get("native_session_id"),
            safe_to_resume=bool(record.get("safe_to_resume", False)),
            resumed=bool(record.get("resumed", False)),
            error=record.get("error"),
            dispatched=bool(record.get("dispatched", False)),
            reported_usage=record.get("reported_usage"),
            runtime_provider=str(record.get("runtime_provider") or "direct_cli"),
        )


class AgentWorker(_SyncAgentBridge):
    """Wrap a registered Harness task adapter for ask/edit/run operations."""

    def __init__(self, harness_adapter, *, worker_label="ACP", validator=None):
        self.harness = harness_adapter
        self.worker_label = worker_label
        if validator is not None:
            validator(harness_adapter)

    @classmethod
    def for_backend(cls, backend, llm_config, **options):
        """Construct an ACP/command-backed or adapter-backed Worker from Harness capabilities."""
        transport = options.pop("transport", None)
        backend_key = _resolve_backend_key(backend)
        if transport in ("acp", "command"):
            llm, acp_kwargs = _build_acp_worker_kwargs(llm_config, options)
            if backend_key == "codex" and options.get("allow_web_search"):
                raise ValueError("Codex Worker requires disabled web search")
            return ACPWorker(backend, llm, transport_kind=transport, **acp_kwargs)
        selected = harness(backend_key)
        if not selected.capabilities.supports_worker:
            raise ValueError(f"Harness {backend} does not provide a Worker")
        if selected.task == "corsi.adapters.target.agent:AgentTarget" and selected.transport in ("acp", "command"):
            if selected.worker_validator:
                if backend_key == "codex" and options.get("allow_web_search"):
                    raise ValueError("Codex Worker requires disabled web search")
            llm, acp_kwargs = _build_acp_worker_kwargs(llm_config, options)
            return ACPWorker(backend, llm, transport_kind=selected.transport, **acp_kwargs)
        adapter = resolve(selected.task)(llm_config, **options)
        validator = resolve(selected.worker_validator) if selected.worker_validator else None
        return cls(adapter, worker_label=selected.worker_label or backend, validator=validator)

    def __getattr__(self, name):
        return getattr(self.harness, name)
