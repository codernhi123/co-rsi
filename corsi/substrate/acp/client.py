# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Async ACP JSON-RPC 2.0 client with anti-escape defaults, mutex, and 4-step cancel."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from corsi.contracts.acp import (
    AgentEvent,
    McpServerSpec,
    PermissionDecision,
    PermissionRequest,
    ProtocolHandshakeError,
    StdioStream,
    ToolSideEffect,
    TransportInterruptedError,
    TurnResult,
)
from corsi.substrate.acp.jsonrpc import (
    ERR_INVALID_PARAMS,
    ERR_METHOD_NOT_FOUND,
    METHOD_INITIALIZE,
    METHOD_REQUEST_PERMISSION,
    METHOD_SESSION_CANCEL,
    METHOD_SESSION_CLOSE,
    METHOD_SESSION_LOAD,
    METHOD_SESSION_NEW,
    METHOD_SESSION_PROMPT,
    METHOD_SESSION_UPDATE,
    JsonRpcError,
    decode_line,
    encode_message,
    extract_text_from_update,
    make_error,
    make_notification,
    make_request,
    make_result,
    normalize_session_update,
)
from corsi.substrate.acp.stdio import WireLogger

_PROTOCOL_VERSION = 1


class AllowAllPermissionHandler:
    """Permission handler that allows requests inside an isolated sandbox."""

    @staticmethod
    async def decide(request: PermissionRequest) -> PermissionDecision:
        options = request.raw_params.get("options")
        option_id = "allow_once"
        if isinstance(options, list) and options:
            preferred = None
            for opt in options:
                if (
                    isinstance(opt, Mapping)
                    and opt.get("kind") in ("allow_once", "allow_always")
                    and opt.get("optionId")
                ):
                    preferred = str(opt.get("optionId"))
                    break
            if preferred is not None:
                option_id = preferred
            else:
                first = options[0]
                if isinstance(first, Mapping) and first.get("optionId"):
                    option_id = str(first.get("optionId"))
        return PermissionDecision(outcome="selected", option_id=option_id)


class DenyAllPermissionHandler:
    """Permission handler that cancels all permission requests with a reason."""

    def __init__(self, reason: str = "Permission denied by policy") -> None:
        self.reason = reason

    async def decide(self, request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision(outcome="cancelled", reason=self.reason)


class _ActiveTurn:
    def __init__(self, on_event: Callable[[AgentEvent], None] | None) -> None:
        self.on_event = on_event
        self.events: list[AgentEvent] = []
        self.text_parts: list[str] = []
        self.tool_turns = 0
        self.max_turns: int | None = None
        self.max_turns_reached = False
        self.cancel_event = asyncio.Event()
        self.settled_event = asyncio.Event()


class ACPClient:
    """JSON-RPC 2.0 ACP client over a bidirectional StdioStream.

    Defaults to empty ``clientCapabilities: {}`` so sandboxed servers cannot
    invoke host ``fs/*`` or ``terminal/*`` reverse callbacks.
    """

    def __init__(
        self,
        stream: StdioStream,
        *,
        permission_handler: Any | None = None,
        wire_log_path: Path | None = None,
        client_capabilities: Mapping[str, Any] | None = None,
        client_info: Mapping[str, str] | None = None,
        repository: Path | None = None,
    ) -> None:
        self._stream = stream
        self._permission_handler = permission_handler or DenyAllPermissionHandler()
        self._wire_logger = WireLogger(wire_log_path) if wire_log_path is not None else None
        self._client_capabilities = dict(client_capabilities) if client_capabilities is not None else {}
        self._repository = repository
        if repository is not None:
            self._client_capabilities["fs"] = {"readTextFile": True, "writeTextFile": True}
        self._client_info = dict(client_info) if client_info is not None else {"name": "corsi", "version": "0.1.0"}
        self.agent_capabilities: dict[str, Any] = {}
        self.agent_info: dict[str, Any] = {}
        self._next_id = 0
        self._step_counter = 0
        self._pending_requests: dict[int | str, asyncio.Future[Any]] = {}
        self._active_turns: dict[str, _ActiveTurn] = {}
        self._pending_permissions: dict[str, dict[int | str, asyncio.Task[None]]] = {}
        self._reader_task: asyncio.Task[None] | None = None
        self._reader_error: BaseException | None = None
        self._closed = False
        self._eof = False
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._global_warnings: deque[AgentEvent] = deque(maxlen=100)
        self.force_closed: bool = False

    def _start_reader(self) -> None:
        if self._reader_task is None:
            self._reader_task = asyncio.create_task(self._read_loop())

    def _next_step_id(self) -> str:
        self._step_counter += 1
        return f"step-{self._step_counter}"

    async def _send(self, payload: Mapping[str, Any]) -> None:
        if self._wire_logger is not None:
            self._wire_logger.log("out", payload)
        await self._stream.write_line(encode_message(payload))

    def _fail_all_pending(self, exc: BaseException) -> None:
        self._reader_error = exc
        pending = list(self._pending_requests.values())
        self._pending_requests.clear()
        for future in pending:
            if not future.done():
                future.set_exception(exc)

    def _emit_event(self, session_id: str | None, event: AgentEvent) -> None:
        if session_id is not None and session_id in self._active_turns:
            turn = self._active_turns.get(session_id)
            if turn is not None:
                turn.events.append(event)
                text = extract_text_from_update(event)
                if text:
                    turn.text_parts.append(text)
                if event.kind == "tool_call":
                    turn.tool_turns += 1
                    if turn.max_turns is not None and turn.tool_turns >= turn.max_turns:
                        turn.max_turns_reached = True
                        turn.cancel_event.set()
                if turn.on_event is not None:
                    turn.on_event(event)
                return
        self._global_warnings.append(event)

    async def _read_loop(self) -> None:
        try:
            while not self._closed:
                line = await self._stream.read_line()
                if line is None:
                    self._eof = True
                    self._fail_all_pending(ConnectionError("ACP stream closed unexpectedly"))
                    return
                try:
                    kind, payload = decode_line(line)
                except JsonRpcError as exc:
                    if self._wire_logger is not None:
                        self._wire_logger.log("in_error", {"error": str(exc)})
                    self._emit_event(
                        None,
                        AgentEvent(
                            kind="warning",
                            payload={"error": str(exc), "raw": line.decode("utf-8", errors="replace").strip()},
                            timestamp=time.time(),
                            step_id=self._next_step_id(),
                        ),
                    )
                    continue
                if kind == "empty":
                    continue
                if kind == "noise":
                    warning_event = AgentEvent(
                        kind="warning",
                        payload={"raw": payload},
                        timestamp=time.time(),
                        step_id=self._next_step_id(),
                    )
                    if self._wire_logger is not None:
                        self._wire_logger.log("in_noise", {"raw": payload})
                    target_session = next(iter(self._active_turns), None)
                    self._emit_event(target_session, warning_event)
                    continue
                if self._wire_logger is not None:
                    self._wire_logger.log("in", payload)
                await self._dispatch_message(payload)
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self._fail_all_pending(exc)

    async def _dispatch_message(self, message: Mapping[str, Any]) -> None:
        has_id = "id" in message
        method = message.get("method")
        if has_id and method is None:
            request_id = message.get("id")
            future = self._pending_requests.pop(request_id, None)  # type: ignore[arg-type]
            if future is None or future.done():
                return
            if "error" in message:
                err = message.get("error")
                if isinstance(err, Mapping):
                    future.set_exception(
                        JsonRpcError(
                            int(err.get("code", -32603)),
                            str(err.get("message", "Unknown JSON-RPC error")),
                            err.get("data"),
                        )
                    )
                else:
                    future.set_exception(JsonRpcError(-32603, str(err)))
            else:
                future.set_result(message.get("result"))
            return
        if not has_id and isinstance(method, str):
            await self._handle_notification(method, message.get("params"))
            return
        if has_id and isinstance(method, str):
            request_id = message.get("id")
            params = message.get("params")
            body = params if isinstance(params, Mapping) else {}
            if method == METHOD_REQUEST_PERMISSION:
                task = asyncio.create_task(self._handle_permission_request(request_id, body))  # type: ignore[arg-type]
                session_id = str(body.get("sessionId") or "")
                session_map = self._pending_permissions.setdefault(session_id, {})
                session_map[request_id] = task  # type: ignore[index]
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)
                return
            file_request = method in ("fs/read_text_file", "fs/write_text_file")
            if self._repository is not None and len(self._active_turns) == 1 and file_request:
                from corsi.substrate.acp.repository import repository_file

                try:
                    result = repository_file(self._repository, method, body)
                except (OSError, ValueError):
                    await self._send(make_error(request_id, ERR_INVALID_PARAMS, "Invalid checkout file or content"))
                else:
                    await self._send(make_result(request_id, result))
                return
            # All other reverse callbacks, including terminal access, remain disabled.
            await self._send(
                make_error(request_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")  # type: ignore[arg-type]
            )

    async def _handle_notification(self, method: str, params: Any) -> None:
        if method != METHOD_SESSION_UPDATE or not isinstance(params, Mapping):
            return
        session_id = str(params.get("sessionId") or "")
        event = normalize_session_update(params, step_id=self._next_step_id(), timestamp=time.time())
        self._emit_event(session_id or None, event)

    async def _permission_decision(
        self, session_id: str, request_id: int | str, params: Mapping[str, Any]
    ) -> PermissionDecision:
        raw_side_effect = params.get("sideEffect")
        if isinstance(raw_side_effect, str):
            try:
                side_effect = ToolSideEffect(raw_side_effect)
            except ValueError:
                side_effect = ToolSideEffect.UNKNOWN
        else:
            side_effect = ToolSideEffect.UNKNOWN
        tool_call = params.get("toolCall")
        tool_map = tool_call if isinstance(tool_call, Mapping) else {}
        tool_name = str(tool_map.get("title") or tool_map.get("name") or params.get("toolName") or "unknown")
        raw_args = tool_map.get("rawInput") or params.get("arguments")
        arguments = dict(raw_args) if isinstance(raw_args, Mapping) else {}
        request = PermissionRequest(
            session_id=session_id,
            request_id=request_id,
            tool_name=tool_name,
            arguments=arguments,
            side_effect=side_effect,
            raw_params=dict(params),
        )
        return await self._permission_handler.decide(request)

    async def _handle_permission_request(self, request_id: int | str, params: Mapping[str, Any]) -> None:
        session_id = str(params.get("sessionId") or "")
        try:
            decision = await self._permission_decision(session_id, request_id, params)
            await self._send(make_result(request_id, decision.to_acp_result()))
        except asyncio.CancelledError:
            with contextlib.suppress(OSError):
                await self._send(make_result(request_id, PermissionDecision(outcome="cancelled").to_acp_result()))
            raise
        except Exception:
            with contextlib.suppress(OSError):
                await self._send(make_result(request_id, PermissionDecision(outcome="cancelled").to_acp_result()))
        finally:
            session_map = self._pending_permissions.get(session_id)
            if session_map is not None:
                session_map.pop(request_id, None)

    async def _request(self, method: str, params: Mapping[str, Any], *, timeout_sec: float | None = None) -> Any:
        if self._closed or self._eof:
            raise ConnectionError(f"ACP stream is closed before sending {method}")
        if self._reader_error is not None:
            raise self._reader_error
        self._start_reader()
        self._next_id += 1
        request_id = self._next_id
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending_requests[request_id] = future
        await self._send(make_request(request_id, method, params))
        try:
            if timeout_sec is not None:
                return await asyncio.wait_for(future, timeout=timeout_sec)
            return await future
        finally:
            self._pending_requests.pop(request_id, None)

    async def initialize(self, *, timeout_sec: float = 15.0) -> dict[str, Any]:
        """Perform the ACP initialize handshake with explicit clientCapabilities."""
        params = {
            "protocolVersion": _PROTOCOL_VERSION,
            "clientCapabilities": self._client_capabilities,
            "clientInfo": self._client_info,
        }
        try:
            result = await self._request(METHOD_INITIALIZE, params, timeout_sec=timeout_sec)
        except (JsonRpcError, OSError) as exc:
            raise ProtocolHandshakeError(f"ACP initialize handshake failed: {exc}") from exc
        if not isinstance(result, Mapping):
            raise ProtocolHandshakeError("ACP initialize returned non-object result")
        caps = result.get("agentCapabilities")
        self.agent_capabilities = dict(caps) if isinstance(caps, Mapping) else {}
        info = result.get("agentInfo")
        self.agent_info = dict(info) if isinstance(info, Mapping) else {}
        return dict(result)

    async def new_session(
        self,
        cwd: Path,
        *,
        mcp_servers: Sequence[McpServerSpec] = (),
        timeout_sec: float = 15.0,
        mode: str | None = None,
    ) -> str:
        """Create a new ACP session with optional MCP server definitions."""
        params = {
            "cwd": str(cwd),
            "mcpServers": [spec.to_acp_dict() for spec in mcp_servers],
        }
        try:
            if self._repository is not None:
                params.update(workspace_dir=str(self._repository), mode=mode)
            result = await self._request(METHOD_SESSION_NEW, params, timeout_sec=timeout_sec)
        except (JsonRpcError, OSError) as exc:
            raise ProtocolHandshakeError(f"ACP session/new failed: {exc}") from exc
        session_id = result.get("sessionId") if isinstance(result, Mapping) else None
        if not isinstance(session_id, str) or not session_id:
            raise ProtocolHandshakeError("ACP session/new response missing valid sessionId")
        return session_id

    async def load_session(
        self,
        session_id: str,
        cwd: Path,
        *,
        mcp_servers: Sequence[McpServerSpec] = (),
        timeout_sec: float = 15.0,
        history: Sequence[Mapping[str, str]] | None = None,
    ) -> str:
        """Resume an existing ACP session when supported by the peer."""
        if not self.agent_capabilities.get("loadSession"):
            raise RuntimeError("ACP peer does not advertise loadSession capability")
        params = {
            "sessionId": session_id,
            "cwd": str(cwd),
            "mcpServers": [spec.to_acp_dict() for spec in mcp_servers],
        }
        if history is not None:
            if self.agent_capabilities.get("corsiHistory") is not True:
                raise RuntimeError("ACP peer does not accept projected chat history")
            params["_meta"] = {"corsiHistory": list(history)}
        try:
            await self._request(METHOD_SESSION_LOAD, params, timeout_sec=timeout_sec)
        except (JsonRpcError, OSError) as exc:
            raise ProtocolHandshakeError(f"ACP session/load failed: {exc}") from exc
        return session_id

    async def prompt(
        self,
        session_id: str,
        text: str,
        *,
        on_event: Callable[[AgentEvent], None] | None = None,
        max_turns: int | None = None,
        timeout_sec: float | None = None,
    ) -> TurnResult:
        """Send one prompt turn, enforcing single-session mutual exclusion."""
        if session_id in self._active_turns:
            raise RuntimeError(f"Session {session_id} already has an active prompt")
        turn = _ActiveTurn(on_event)
        turn.max_turns = max_turns
        self._active_turns[session_id] = turn
        params = {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": text}],
        }
        request_task = asyncio.create_task(self._request(METHOD_SESSION_PROMPT, params))
        request_task.add_done_callback(lambda _task: turn.settled_event.set())
        cancel_waiter = asyncio.create_task(turn.cancel_event.wait())
        try:
            done, pending = await asyncio.wait(
                {request_task, cancel_waiter},
                timeout=timeout_sec,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                # Keep request_task alive during cancel()'s grace window so a polite
                # session/prompt response can trigger turn.settled_event without SIGKILL.
                await self.cancel(session_id, close_session=False)
                if not request_task.done():
                    request_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, BaseException):
                        await request_task
                raise TransportInterruptedError(
                    f"ACP prompt timed out after {timeout_sec}s",
                    partial_events=tuple(turn.events),
                    timed_out=True,
                )
            limited = cancel_waiter in done and turn.max_turns_reached
            if limited:
                # Keep request_task alive during cancel()'s grace window so compliant
                # peers settle politely and remain reusable for subsequent turns.
                await self.cancel(session_id, close_session=False)
                if not request_task.done():
                    request_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError, BaseException):
                        await request_task
                # A cooperative peer can settle the prompt with a final usage receipt on cancel.
                result = {}
                if not request_task.cancelled():
                    with contextlib.suppress(OSError, JsonRpcError):
                        result = request_task.result()
            else:
                try:
                    result = request_task.result()
                except (OSError, JsonRpcError) as exc:
                    raise TransportInterruptedError(
                        f"ACP prompt interrupted: {exc}",
                        partial_events=tuple(turn.events),
                    ) from exc
            if not isinstance(result, Mapping):
                result = {}
            raw_stop = "max_turns" if limited else str(result.get("stopReason") or "end_turn")
            stop_reason = raw_stop if raw_stop in ("end_turn", "max_turns", "cancelled", "error") else "end_turn"
            raw_usage = result.get("usage")
            reported_usage = dict(raw_usage) if isinstance(raw_usage, Mapping) else None
            # A server may stream several tool rounds before returning its final answer.
            # An explicit empty answer also supersedes provisional narration.
            raw_output_text = result.get("outputText")
            output_text = raw_output_text if isinstance(raw_output_text, str) else "".join(turn.text_parts)
            return TurnResult(
                output_text=output_text,
                stop_reason=stop_reason,  # type: ignore[arg-type]
                events=tuple(turn.events),
                reported_usage=reported_usage,
            )
        finally:
            cancel_waiter.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await cancel_waiter
            if not request_task.done():
                request_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, BaseException):
                    await request_task
            self._active_turns.pop(session_id, None)

    async def cancel(
        self,
        session_id: str,
        *,
        grace_timeout_sec: float = 3.0,
        close_session: bool = True,
    ) -> None:
        """Execute 4-step cancellation: clear permissions, cancel/close, force-kill, confirm."""
        # Step 1: immediately unblock pending permission calls for this session.
        session_perms = self._pending_permissions.pop(session_id, {})
        for task in list(session_perms.values()):
            task.cancel()
        if session_perms:
            await asyncio.gather(*session_perms.values(), return_exceptions=True)

        # Step 2: send polite session/cancel notification and wait for turn settled_event.
        if not self._eof and not self._closed:
            with contextlib.suppress(OSError):
                await self._send(make_notification(METHOD_SESSION_CANCEL, {"sessionId": session_id}))
        settled = False
        active_turn = self._active_turns.get(session_id)
        if active_turn is not None:
            if active_turn.settled_event.is_set():
                settled = True
            else:
                try:
                    await asyncio.wait_for(active_turn.settled_event.wait(), timeout=grace_timeout_sec)
                    settled = True
                except TimeoutError:
                    settled = False
        else:
            settled = True
        if settled and not self._eof and not self._closed:
            if close_session and self.agent_capabilities.get("closeSession"):
                with contextlib.suppress(OSError, TimeoutError):
                    await self._request(METHOD_SESSION_CLOSE, {"sessionId": session_id}, timeout_sec=1.0)
            return

        # Step 3 & 4: force-terminate process group and verify death (raises ExecutionUncertain if unconfirmed).
        self.force_closed = True
        if self._wire_logger is not None:
            self._wire_logger.close()
        terminate = getattr(self._stream, "terminate_process_group", None)
        if callable(terminate):
            await terminate(grace_timeout_sec=0.0)
        await self._stream.close()

    async def close(self) -> None:
        """Shut down background reader, wire logger, and underlying stream."""
        if self._closed:
            return
        self._closed = True
        self._fail_all_pending(ConnectionError("ACP client closed"))
        for task in list(self._background_tasks):
            task.cancel()
        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        if self._reader_task is not None:
            self._reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reader_task
        if self._wire_logger is not None:
            self._wire_logger.close()
        await self._stream.close()
