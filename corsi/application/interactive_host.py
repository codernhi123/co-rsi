# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unified InteractiveHost shared by Lab and CLI for ACP entry-side dual-mode editing."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import os
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from corsi.application.plan import build_plan, format_plan_text
from corsi.application.recipe.editable import (
    EditableRecipeSnapshot,
    RecipeHashConflictError,
    read_editable_recipe,
    update_editable_recipe,
)
from corsi.contracts.acp import (
    AgentEvent,
    McpServerSpec,
    PermissionDecision,
    PermissionHandler,
    PermissionRequest,
    SpawnSpec,
    ToolSideEffect,
    TurnResult,
)
from corsi.substrate.acp import ACPClient, SubprocessStdioStream

ConfirmationCallback = Callable[["ConfirmationCard"], PermissionDecision | Awaitable[PermissionDecision]]


@dataclass(frozen=True)
class ConfirmationCard:
    """Single rich confirmation payload rendered by CO-RSI frontends before EXECUTE_RUN."""

    request: PermissionRequest
    summary_text: str
    plan: dict[str, Any] | None = None


class FrontendPermissionHandler:
    """Restrict the interactive CLI to platform tools. Lab supplies its own policy."""

    _READ_TOOLS = frozenset({
        "catalog_list_examples", "catalog_get_example", "recipe_read", "recipe_plan",
        "doctor_check", "report_read_records", "run_status", "run_prepare",
    })

    def __init__(
        self,
        on_confirm: ConfirmationCallback | None = None,
        *,
        recipe_path_provider: Callable[[], Path | None] | None = None,
        cwd_provider: Callable[[], Path | None] | None = None,
    ) -> None:
        self._on_confirm = on_confirm
        self._recipe_path_provider = recipe_path_provider
        self._cwd_provider = cwd_provider

    async def decide(self, request: PermissionRequest) -> PermissionDecision:
        if request.side_effect == ToolSideEffect.READ_ONLY and request.tool_name in self._READ_TOOLS:
            return PermissionDecision(outcome="selected", option_id="allow_once")
        if request.side_effect == ToolSideEffect.WRITE_CONFIG and request.tool_name in (
            "recipe_patch", "run_start", "run_stop", "run_resume"
        ):
            return PermissionDecision(outcome="selected", option_id="allow_once")
        if request.side_effect != ToolSideEffect.EXECUTE_RUN or request.tool_name not in (
            "run_prepare", "run_start", "run_stop"
        ):
            return PermissionDecision(outcome="cancelled", reason="Use a registered CO-RSI tool")
        plan: dict[str, Any] | None = None
        summary = f"Execute run action requested by tool '{request.tool_name}'"
        recipe_path: Path | None = None
        arg_path = request.arguments.get("path") if isinstance(request.arguments, Mapping) else None
        if isinstance(arg_path, str) and arg_path.strip():
            candidate = Path(arg_path)
            cwd = self._cwd_provider() if self._cwd_provider is not None else None
            if not candidate.is_absolute() and cwd is not None:
                candidate = cwd / candidate
            recipe_path = candidate
        elif self._recipe_path_provider is not None:
            recipe_path = self._recipe_path_provider()
        if recipe_path is not None and recipe_path.is_file():
            try:
                plan = build_plan(recipe_path)
                summary = format_plan_text(plan)
            except Exception as exc:
                summary = f"Execute run action requested for {recipe_path.name} (plan preview failed: {exc})"
        card = ConfirmationCard(request=request, summary_text=summary, plan=plan)
        if self._on_confirm is None:
            return PermissionDecision(outcome="cancelled", reason="No interactive confirmation handler configured")
        decision = self._on_confirm(card)
        if inspect.isawaitable(decision):
            decision = await decision
        return decision


def default_liteagent_spawn_spec(
    *,
    ask_permission_for_writes: bool = True,
    extra_args: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
) -> SpawnSpec:
    """Build the default SpawnSpec launching the built-in LiteAgent ACP stdio server."""
    command: list[str] = [sys.executable, "-m", "corsi.harness.liteagent.acp_server"]
    if ask_permission_for_writes:
        command.append("--ask-permission-for-writes")
    command.extend(extra_args)
    return SpawnSpec(command=tuple(command), env=dict(env or {}))


def default_corsi_mcp_spec(
    *,
    workspace_root: Path | None = None,
    smoke_max_attempts: int = 1,
) -> McpServerSpec:
    """Build the stdio McpServerSpec that launches corsi-mcp via python -m corsi.mcp."""
    command: list[str] = [sys.executable, "-m", "corsi.mcp"]
    if workspace_root is not None:
        command.extend(["--workspace-root", str(workspace_root)])
    command.extend(["--smoke-max-attempts", str(smoke_max_attempts)])
    env: dict[str, str] = {}
    for key in ("PYTHONPATH", "CORSI_HOME"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    return McpServerSpec(name="corsi-mcp", transport="stdio", command=tuple(command), env=env)


class InteractiveHost:
    """Manage one ACP assistant session decoupled from durable Run ID and recipe.yaml state."""

    def __init__(
        self,
        *,
        on_confirm: ConfirmationCallback | None = None,
        permission_handler: PermissionHandler | None = None,
        client_capabilities: Mapping[str, Any] | None = None,
        inherit_env: bool = True,
        smoke_max_attempts: int = 1,
        wire_log_path: Path | None = None,
    ) -> None:
        self._client_capabilities = dict(client_capabilities) if client_capabilities is not None else {}
        self._inherit_env = inherit_env
        self._smoke_max_attempts = smoke_max_attempts
        self._wire_log_path = wire_log_path
        self._permission_handler: PermissionHandler = (
            permission_handler
            if permission_handler is not None
            else FrontendPermissionHandler(
                on_confirm=on_confirm,
                recipe_path_provider=lambda: self.recipe_path,
                cwd_provider=lambda: self._cwd,
            )
        )
        self._client: ACPClient | None = None
        self._starting_task: asyncio.Task[Any] | None = None
        self._cwd: Path | None = None
        self.session_id: str | None = None
        self.active_run_id: str | None = None
        self.recipe_path: Path | None = None
        self.recipe_snapshot: EditableRecipeSnapshot | None = None

    def attach_recipe(self, path: str | Path) -> EditableRecipeSnapshot:
        """Bind an unfrozen recipe.yaml file and record its initial SHA-256 snapshot."""
        snap = read_editable_recipe(path)
        self.recipe_path = snap.path
        self.recipe_snapshot = snap
        return snap

    def set_active_run(self, run_id: str | None) -> None:
        """Record the durable Run ID decoupled from ephemeral ACP session state."""
        self.active_run_id = run_id

    def apply_manual_edit(
        self,
        *,
        expected_sha256: str,
        content: str | None = None,
        patch: Mapping[str, Any] | None = None,
        validate: bool = True,
    ) -> EditableRecipeSnapshot:
        """Apply a manual UI/editor change to the attached recipe.yaml with CAS protection."""
        if self.recipe_path is None:
            raise ValueError("No recipe.yaml attached to InteractiveHost")
        snap = update_editable_recipe(
            self.recipe_path,
            expected_sha256=expected_sha256,
            content=content,
            patch=patch,
            validate=validate,
        )
        self.recipe_snapshot = snap
        return snap

    def sync_recipe_from_disk(self) -> tuple[bool, EditableRecipeSnapshot | None]:
        """Refresh the cached recipe snapshot after external disk writes (e.g., agent Edit/Write)."""
        if self.recipe_path is None or not self.recipe_path.is_file():
            had_snapshot = self.recipe_snapshot is not None
            self.recipe_snapshot = None
            return had_snapshot, None
        current = read_editable_recipe(self.recipe_path)
        previous_sha = self.recipe_snapshot.sha256 if self.recipe_snapshot is not None else None
        changed = previous_sha != current.sha256
        self.recipe_snapshot = current
        return changed, current

    async def start(
        self,
        spawn_spec: SpawnSpec,
        *,
        cwd: Path,
        inject_corsi_mcp: bool = True,
        extra_mcp_servers: Sequence[McpServerSpec] = (),
        resume: tuple[str, Sequence[Mapping[str, str]]] | None = None,
        timeout_sec: float = 15.0,
    ) -> str:
        """Start an ACP backend process, initialize it, and open a new session."""
        await self.close()
        resolved_cwd = Path(cwd).resolve()
        self._cwd = resolved_cwd
        current_task = asyncio.current_task()
        self._starting_task = current_task
        stream: SubprocessStdioStream | None = None
        client: ACPClient | None = None
        try:
            stream = await SubprocessStdioStream.spawn(spawn_spec, cwd=resolved_cwd, inherit_env=self._inherit_env)
            client = ACPClient(
                stream,
                permission_handler=self._permission_handler,
                wire_log_path=self._wire_log_path,
                client_capabilities=self._client_capabilities,
            )
            await client.initialize(timeout_sec=timeout_sec)
            mcp_servers: list[McpServerSpec] = []
            if inject_corsi_mcp:
                mcp_servers.append(
                    default_corsi_mcp_spec(
                        workspace_root=resolved_cwd,
                        smoke_max_attempts=self._smoke_max_attempts,
                    )
                )
            mcp_servers.extend(extra_mcp_servers)
            if resume is None:
                session_id = await client.new_session(resolved_cwd, mcp_servers=mcp_servers, timeout_sec=timeout_sec)
            else:
                session_id = await client.load_session(
                    resume[0], resolved_cwd, history=resume[1], mcp_servers=mcp_servers, timeout_sec=timeout_sec
                )
        except BaseException:
            if client is not None:
                await client.close()
            elif stream is not None:
                await stream.close()
            raise
        finally:
            if self._starting_task is current_task:
                self._starting_task = None
        self._client = client
        self.session_id = session_id
        return session_id

    async def switch_backend(
        self,
        new_spawn_spec: SpawnSpec,
        *,
        cwd: Path | None = None,
        inject_corsi_mcp: bool = True,
        extra_mcp_servers: Sequence[McpServerSpec] = (),
        timeout_sec: float = 15.0,
    ) -> str:
        """Switch to another ACP backend with a fresh session while preserving Run ID and recipe state."""
        target_cwd = Path(cwd).resolve() if cwd is not None else self._cwd
        if target_cwd is None:
            raise ValueError("Cannot switch backend without a working directory")
        saved_run_id = self.active_run_id
        saved_recipe_path = self.recipe_path
        session_id = await self.start(
            new_spawn_spec,
            cwd=target_cwd,
            inject_corsi_mcp=inject_corsi_mcp,
            extra_mcp_servers=extra_mcp_servers,
            timeout_sec=timeout_sec,
        )
        self.active_run_id = saved_run_id
        if saved_recipe_path is not None and saved_recipe_path.is_file():
            self.recipe_path = saved_recipe_path
            self.sync_recipe_from_disk()
        return session_id

    async def send_message(
        self,
        text: str,
        *,
        on_event: Callable[[AgentEvent], None] | None = None,
        max_turns: int | None = None,
        timeout_sec: float | None = None,
    ) -> tuple[TurnResult, bool, EditableRecipeSnapshot | None]:
        """Send one user turn and return (TurnResult, recipe_changed_on_disk, latest_snapshot)."""
        if self._client is None or self.session_id is None:
            raise RuntimeError("InteractiveHost session is not started")
        turn = await self._client.prompt(
            self.session_id,
            text,
            on_event=on_event,
            max_turns=max_turns,
            timeout_sec=timeout_sec,
        )
        changed, latest = self.sync_recipe_from_disk()
        return turn, changed, latest

    async def cancel(self, *, grace_timeout_sec: float = 3.0) -> None:
        """Cancel the currently active turn in the active ACP session."""
        if self._client is not None and self.session_id is not None:
            await self._client.cancel(self.session_id, grace_timeout_sec=grace_timeout_sec)

    async def close(self) -> None:
        """Close the active ACP client and subprocess cleanly without clearing Run ID or recipe state."""
        starting = self._starting_task
        current = asyncio.current_task()
        if starting is not None and starting is not current and not starting.done():
            starting.cancel()
            with contextlib.suppress(BaseException):
                await starting
        self._starting_task = None
        client = self._client
        self._client = None
        self.session_id = None
        if client is not None:
            await client.close()


__all__ = [
    "ConfirmationCard",
    "ConfirmationCallback",
    "EditableRecipeSnapshot",
    "FrontendPermissionHandler",
    "InteractiveHost",
    "RecipeHashConflictError",
    "default_corsi_mcp_spec",
    "default_liteagent_spawn_spec",
]
