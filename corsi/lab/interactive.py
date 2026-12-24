# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RSI Lab facade over the shared InteractiveHost for ACP dual-mode sessions."""

from __future__ import annotations

import asyncio
import contextlib
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from corsi.application.interactive_host import (
    ConfirmationCallback,
    EditableRecipeSnapshot,
    InteractiveHost,
    RecipeHashConflictError,
)
from corsi.application.interactive_host import (
    default_liteagent_spawn_spec as _host_liteagent_spawn_spec,
)
from corsi.contracts.acp import AgentEvent, SpawnSpec, TurnResult
from corsi.report import records

_MAX_EVENTS = 200


class SessionBusyError(RuntimeError):
    """Raised when a turn or harness switch overlaps an in-flight interactive turn."""


def default_liteagent_spawn_spec(
    *,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    max_turns: int = 10,
    extra_env: Mapping[str, str] | None = None,
) -> SpawnSpec:
    """Build the default SpawnSpec launching the lightweight built-in LiteAgent ACP server.

    Credentials are passed via subprocess environment variables, never CLI argv.
    """
    env: dict[str, str] = {}
    if os.environ.get("PYTHONPATH"):
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
    if extra_env:
        env.update(extra_env)
    for env_key, value in (
        ("OPENAI_MODEL", model),
        ("OPENAI_BASE_URL", base_url),
        ("OPENAI_API_KEY", api_key),
    ):
        if value is not None:
            env[env_key] = value
    return _host_liteagent_spawn_spec(
        ask_permission_for_writes=True,
        extra_args=("--max-turns", str(max_turns)),
        env=env,
    )


def _serialize_event(ev: AgentEvent) -> dict[str, Any]:
    return {
        "kind": ev.kind,
        "payload": dict(ev.payload),
        "timestamp": ev.timestamp or time.time(),
        "step_id": ev.step_id,
    }


class LabInteractiveController:
    """Lab Web shell controller delegating session lifecycle and CAS sync to InteractiveHost."""

    def __init__(
        self,
        workspace_dir: str | Path,
        *,
        on_confirm: ConfirmationCallback | None = None,
        smoke_max_attempts: int = 1,
        wire_log_path: Path | None = None,
    ) -> None:
        self.workspace_dir = Path(workspace_dir).resolve()
        self.host = InteractiveHost(
            on_confirm=on_confirm,
            smoke_max_attempts=smoke_max_attempts,
            wire_log_path=wire_log_path,
        )
        self._state_lock = threading.RLock()
        self._busy = False
        self._active_task: asyncio.Task[Any] | None = None
        self._events: list[dict[str, Any]] = []
        self._harness_label = "liteagent"

    @property
    def session_id(self) -> str | None:
        return self.host.session_id

    @property
    def active_run_id(self) -> str | None:
        return self.host.active_run_id

    @property
    def busy(self) -> bool:
        with self._state_lock:
            return self._busy

    def _begin_busy(self, task: asyncio.Task[Any] | None = None) -> None:
        with self._state_lock:
            if self._busy:
                raise SessionBusyError("Interactive session is busy with an in-flight request")
            self._busy = True
            self._active_task = task

    def _end_busy(self, task: asyncio.Task[Any] | None = None) -> None:
        with self._state_lock:
            if task is None or self._active_task is task:
                self._active_task = None
                self._busy = False

    def _record_event(self, ev: AgentEvent) -> None:
        entry = _serialize_event(ev)
        with self._state_lock:
            self._events.append(entry)
            if len(self._events) > _MAX_EVENTS:
                self._events = self._events[-_MAX_EVENTS:]

    def status(self, *, since: int = 0) -> dict[str, Any]:
        """Return a thread-safe snapshot of session state, recipe metadata, and recent events."""
        with self._state_lock:
            busy = self._busy
            total_events = len(self._events)
            safe_since = max(0, min(since, total_events))
            events = list(self._events[safe_since:])
            harness_label = self._harness_label
            snap = self.host.recipe_snapshot
            session_id = self.host.session_id
            active_run_id = self.host.active_run_id
        recipe_info = (
            {"attached": True, "path": str(snap.path), "sha256": snap.sha256}
            if snap is not None
            else {"attached": False, "path": None, "sha256": None}
        )
        return {
            "active": session_id is not None,
            "session_id": session_id,
            "active_run_id": active_run_id,
            "busy": busy,
            "harness": harness_label,
            "recipe": recipe_info,
            "events": events,
            "event_cursor": total_events,
        }

    def attach_recipe(self, path: str | Path) -> EditableRecipeSnapshot:
        with self._state_lock:
            return self.host.attach_recipe(path)

    def read_recipe(self) -> dict[str, Any]:
        with self._state_lock:
            changed, snap = self.host.sync_recipe_from_disk()
        if snap is None:
            return {"attached": False, "path": None, "sha256": None, "content": None, "changed": False}
        return {
            "attached": True,
            "path": str(snap.path),
            "sha256": snap.sha256,
            "content": snap.content,
            "changed": changed,
        }

    def save_recipe_from_ui(
        self,
        *,
        expected_sha256: str,
        content: str | None = None,
        patch: Mapping[str, Any] | None = None,
        validate: bool = True,
    ) -> dict[str, Any]:
        with self._state_lock:
            try:
                snap = self.host.apply_manual_edit(
                    expected_sha256=expected_sha256,
                    content=content,
                    patch=patch,
                    validate=validate,
                )
            except RecipeHashConflictError as exc:
                return {
                    "status": "hash_conflict",
                    "path": str(exc.path),
                    "expected_sha256": exc.expected_sha256,
                    "current_sha256": exc.current_sha256,
                }
        return {"status": "updated", "path": str(snap.path), "sha256": snap.sha256, "content": snap.content}

    async def start(
        self,
        spawn_spec: SpawnSpec | None = None,
        *,
        inject_corsi_mcp: bool = True,
        harness_label: str = "liteagent",
        recipe_path: str | Path | None = None,
    ) -> str:
        task = asyncio.current_task()
        self._begin_busy(task)
        try:
            if recipe_path is not None:
                self.attach_recipe(recipe_path)
            spec = spawn_spec or default_liteagent_spawn_spec()
            session_id = await self.host.start(spec, cwd=self.workspace_dir, inject_corsi_mcp=inject_corsi_mcp)
            with self._state_lock:
                self._events.clear()
                self._harness_label = harness_label
            return session_id
        finally:
            self._end_busy(task)

    async def switch_harness(
        self,
        new_spawn_spec: SpawnSpec,
        *,
        inject_corsi_mcp: bool = True,
        harness_label: str = "custom",
    ) -> str:
        task = asyncio.current_task()
        self._begin_busy(task)
        try:
            session_id = await self.host.switch_backend(
                new_spawn_spec,
                cwd=self.workspace_dir,
                inject_corsi_mcp=inject_corsi_mcp,
            )
            with self._state_lock:
                self._harness_label = harness_label
            return session_id
        finally:
            self._end_busy(task)

    async def send_turn(
        self,
        text: str,
        *,
        on_event: Callable[[AgentEvent], None] | None = None,
    ) -> dict[str, Any]:
        task = asyncio.current_task()
        self._begin_busy(task)
        turn_events: list[dict[str, Any]] = []

        def _capture(ev: AgentEvent) -> None:
            self._record_event(ev)
            turn_events.append(_serialize_event(ev))
            if on_event is not None:
                on_event(ev)

        try:
            turn: TurnResult
            turn, changed, snap = await self.host.send_message(text, on_event=_capture)
            return {
                "session_id": self.host.session_id,
                "active_run_id": self.host.active_run_id,
                "output_text": turn.output_text,
                "stop_reason": turn.stop_reason,
                "reported_usage": turn.reported_usage,
                "events": turn_events,
                "recipe_changed": changed,
                "recipe_sha256": snap.sha256 if snap is not None else None,
            }
        finally:
            self._end_busy(task)

    @staticmethod
    def get_run_records(
        run_dir: str | Path,
        *,
        stream: str = "archive",
        cursor: dict[str, Any] | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        return records.page(Path(run_dir).resolve(), stream=stream, cursor=cursor, limit=limit)

    @staticmethod
    def external_spawn_spec(command: Sequence[str], *, env: Mapping[str, str] | None = None) -> SpawnSpec:
        return SpawnSpec(command=tuple(command), env=dict(env or {}))

    async def close(self) -> None:
        """Cancel any active task and close the ACP host before clearing busy state."""
        current = asyncio.current_task()
        with self._state_lock:
            active_task = self._active_task
        if active_task is not None and active_task is not current and not active_task.done():
            active_task.cancel()
        try:
            await self.host.close()
        finally:
            if active_task is not None and active_task is not current and not active_task.done():
                with contextlib.suppress(BaseException):
                    await active_task
            self._end_busy(active_task)
