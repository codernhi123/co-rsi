# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified ACP gameplay conversation owned by one seat and match."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping, Sequence
from copy import deepcopy
from pathlib import Path
from typing import Any

from corsi.substrate.process.pythonpath import filtered_pythonpath_value


class AcpConversation:
    """Keep a single persistent ACP session; never silently reset on failure."""

    def __init__(
        self,
        backend: str,
        model: Mapping[str, Any] | None,
        instructions: str,
        directory: str | Path,
        *,
        adapter_command: Sequence[str] | None = None,
        gateway_url: str | None = None,
        max_turns: int = 2,
    ) -> None:
        self.backend = backend
        self.model = deepcopy(dict(model)) if model else {}
        self.instructions = instructions
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=False)
        self.workspace = self.directory / "workspace"
        self.workspace.mkdir(mode=0o700)
        self.home_dir = self.directory / "home"
        self.home_dir.mkdir(mode=0o700)
        self.adapter_command = tuple(adapter_command or ())
        self.gateway_url = gateway_url
        self.max_turns = max_turns
        self._provider: Any = None
        self._runtime_handle: Any = None
        self._session: Any = None
        self._sent_instructions = False
        self.session_id: str | None = None
        self.closed = False
        self.failed = False
        self.lock = asyncio.Lock()

    def _build_model_env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        api_key = self.model.get("api_key") or os.environ.get("OPENAI_API_KEY")
        base_url = self.model.get("base_url") or os.environ.get("OPENAI_BASE_URL")
        model_name = self.model.get("model_name") or os.environ.get("MODEL_NAME")
        if api_key:
            env["OPENAI_API_KEY"] = str(api_key)
        if base_url:
            env["OPENAI_BASE_URL"] = str(base_url)
        if model_name:
            env["OPENAI_MODEL"] = str(model_name)
        pythonpath = filtered_pythonpath_value()
        if pythonpath:
            env.setdefault("PYTHONPATH", pythonpath)
        return env

    async def _start(self) -> None:
        from corsi.harness.registry import HARNESSES
        from corsi.harness.transport import ACPTransport
        from corsi.substrate.acp import AllowAllPermissionHandler

        model_env = self._build_model_env()
        entry = HARNESSES.get(self.backend)
        provider_kind = entry.runtime_provider if entry is not None else "direct_cli"
        if self.gateway_url:
            from corsi.harness.runtime.jiuwenswarm import RemoteGatewayRuntimeProvider

            self._provider = RemoteGatewayRuntimeProvider(
                self.gateway_url,
                backend=self.backend,
                home_dir=self.home_dir,
                model_env=model_env or None,
                adapter_command=self.adapter_command,
            )
        elif provider_kind == "jiuwenswarm" and not self.adapter_command:
            from corsi.harness.runtime.jiuwenswarm import JiuwenSwarmRuntimeProvider

            self._provider = JiuwenSwarmRuntimeProvider(
                backend=self.backend,
                home_dir=self.home_dir,
                model_env=model_env or None,
            )
        else:
            from corsi.harness.runtime.direct_cli import DirectCliRuntimeProvider

            self._provider = DirectCliRuntimeProvider(
                self.backend,
                home_dir=self.home_dir,
                adapter_command=self.adapter_command,
                model_env=model_env or None,
            )

        self._runtime_handle = await self._provider.start(
            working_dir=self.workspace,
            home_dir=self.home_dir,
            model_env=model_env or None,
            adapter_command=self.adapter_command,
        )
        transport = ACPTransport(session_mode="continuous", max_turns=self.max_turns)
        self._session = await transport.open_session(
            self._runtime_handle.spawn_spec,
            cwd=self.workspace,
            permission_handler=AllowAllPermissionHandler(),
        )
        self.session_id = self._session.session_id

    async def _shutdown(self) -> None:
        session, self._session = self._session, None
        provider, self._provider = self._provider, None
        handle, self._runtime_handle = self._runtime_handle, None
        if session is None and handle is None:
            return

        async def finish() -> None:
            first_error: BaseException | None = None
            if session is not None:
                try:
                    await session.close()
                except BaseException as exc:
                    first_error = exc
            if provider is not None and handle is not None:
                try:
                    await provider.stop(handle)
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
            if first_error is not None:
                raise first_error

        cleanup = asyncio.create_task(finish())
        try:
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            cleanup.result()
        except BaseException as exc:
            from corsi.kernel.evaluation.evaluator import ExecutionUncertain

            raise ExecutionUncertain(f"ACP player cleanup unconfirmed for {self.backend}") from exc

    async def ask(self, prompt: str, timeout: float) -> tuple[str, dict[str, Any]]:
        async with self.lock:
            if self.closed or self.failed:
                raise RuntimeError("ACP conversation is closed or failed")
            try:
                async with asyncio.timeout(timeout):
                    if self._session is None:
                        await self._start()
                    effective_prompt = prompt
                    if not self._sent_instructions and self.instructions:
                        effective_prompt = f"{self.instructions}\n\n{prompt}"
                        self._sent_instructions = True
                    turn = await self._session.prompt(effective_prompt, timeout_sec=timeout)
                    if turn.stop_reason not in ("end_turn", "max_turns"):
                        raise RuntimeError(f"ACP conversation stopped with stop_reason={turn.stop_reason!r}")
                return turn.output_text, {
                    "backend": self.backend,
                    "status": "finished",
                    "error": None,
                    "native_session_id": self.session_id,
                    "usage": dict(turn.reported_usage) if isinstance(turn.reported_usage, Mapping) else {},
                    "runtime": "acp",
                }
            except BaseException:
                self.failed = True
                await self._shutdown()
                raise

    async def close(self) -> None:
        async with self.lock:
            self.closed = True
            await self._shutdown()
