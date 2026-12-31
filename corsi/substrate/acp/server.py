# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Minimal NDJSON ACP JSON-RPC 2.0 server for LiteAgent and offline loopback tests."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Protocol

from corsi.contracts.acp import StdioStream
from corsi.substrate.acp.jsonrpc import (
    ERR_INTERNAL,
    ERR_INVALID_REQUEST,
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
    make_error,
    make_notification,
    make_request,
    make_result,
)
from corsi.substrate.acp.stdio import DEFAULT_STREAM_LIMIT

EmitUpdateFn = Callable[[Mapping[str, Any]], Awaitable[None]]
RequestPermissionFn = Callable[[Mapping[str, Any]], Awaitable[dict[str, Any]]]


class AgentSessionBackend(Protocol):
    """Backend protocol wrapped by ACPServer."""

    async def new_session(self, cwd: str, mcp_servers: list[dict[str, Any]]) -> str:
        ...

    async def prompt(
        self,
        session_id: str,
        text: str,
        emit_update: EmitUpdateFn,
        request_permission: RequestPermissionFn,
    ) -> Mapping[str, Any]:
        ...

    async def cancel(self, session_id: str) -> None:
        ...


class _StdioPipeStream:
    """Async StdioStream adapter wrapping process stdin/stdout."""

    def __init__(self, reader: asyncio.StreamReader, write_lock: asyncio.Lock) -> None:
        self._reader = reader
        self._write_lock = write_lock

    async def write_line(self, line: bytes) -> None:
        async with self._write_lock:
            sys.stdout.buffer.write(line)
            sys.stdout.buffer.flush()

    async def read_line(self) -> bytes | None:
        line = await self._reader.readline()
        if not line:
            return None
        return line

    @staticmethod
    async def close() -> None:
        return None


class ACPServer:
    """Concurrent NDJSON ACP server handling prompt tasks and out-of-band cancel."""

    def __init__(
        self,
        backend: AgentSessionBackend,
        *,
        stream: StdioStream | None = None,
        agent_info: Mapping[str, str] | None = None,
        agent_capabilities: Mapping[str, Any] | None = None,
    ) -> None:
        self._backend = backend
        self._stream = stream
        self._agent_info = dict(agent_info) if agent_info is not None else {"name": "corsi-acp", "version": "0.1.0"}
        self._agent_capabilities = dict(agent_capabilities) if agent_capabilities is not None else {}
        self._next_id = 0
        self._pending_responses: dict[int | str, asyncio.Future[Any]] = {}
        self._pending_response_sessions: dict[int | str, str] = {}
        self._prompt_tasks: dict[str, asyncio.Task[None]] = {}
        self._write_lock = asyncio.Lock()

    async def _send(self, stream: StdioStream, payload: Mapping[str, Any]) -> None:
        async with self._write_lock:
            await stream.write_line(encode_message(payload))

    async def _call_client(
        self,
        stream: StdioStream,
        method: str,
        params: Mapping[str, Any],
        *,
        session_id: str = "",
    ) -> Any:
        self._next_id += 1
        request_id = f"srv-{self._next_id}"
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        self._pending_responses[request_id] = future
        if session_id:
            self._pending_response_sessions[request_id] = session_id
        await self._send(stream, make_request(request_id, method, params))
        try:
            return await future
        finally:
            self._pending_responses.pop(request_id, None)
            self._pending_response_sessions.pop(request_id, None)

    def _cancel_session_permissions(self, session_id: str) -> None:
        for req_id, sid in list(self._pending_response_sessions.items()):
            if sid != session_id:
                continue
            self._pending_response_sessions.pop(req_id, None)
            future = self._pending_responses.pop(req_id, None)
            if future is not None and not future.done():
                future.cancel()

    async def serve(self) -> None:
        """Serve ACP requests until EOF on stdin/stream."""
        stream = self._stream
        if stream is None:
            loop = asyncio.get_running_loop()
            reader = asyncio.StreamReader(limit=DEFAULT_STREAM_LIMIT)
            protocol = asyncio.StreamReaderProtocol(reader)
            await loop.connect_read_pipe(lambda: protocol, sys.stdin.buffer)
            stream = _StdioPipeStream(reader, asyncio.Lock())
        try:
            while True:
                line = await stream.read_line()
                if line is None:
                    break
                try:
                    kind, message = decode_line(line)
                except JsonRpcError as exc:
                    await self._send(stream, make_error("unknown", exc.code, exc.message))
                    continue
                if kind != "message":
                    continue
                await self._dispatch(stream, message)
        finally:
            for task in list(self._prompt_tasks.values()):
                task.cancel()
            if self._prompt_tasks:
                await asyncio.gather(*self._prompt_tasks.values(), return_exceptions=True)

    async def _dispatch(self, stream: StdioStream, message: Mapping[str, Any]) -> None:
        has_id = "id" in message
        method = message.get("method")
        if has_id and method is None:
            request_id = message.get("id")
            future = self._pending_responses.pop(request_id, None)  # type: ignore[arg-type]
            if future is not None and not future.done():
                if "error" in message:
                    err = message.get("error")
                    if isinstance(err, Mapping):
                        future.set_exception(JsonRpcError(int(err.get("code", -32603)), str(err.get("message", ""))))
                    else:
                        future.set_exception(JsonRpcError(-32603, str(err)))
                else:
                    future.set_result(message.get("result"))
            return
        if not isinstance(method, str):
            return
        params = message.get("params")
        body = params if isinstance(params, Mapping) else {}
        if method == METHOD_SESSION_CANCEL:
            session_id = str(body.get("sessionId") or "")
            self._cancel_session_permissions(session_id)
            await self._backend.cancel(session_id)
            return
        if not has_id:
            return
        request_id = message.get("id")
        if method == METHOD_INITIALIZE:
            await self._send(
                stream,
                make_result(
                    request_id,  # type: ignore[arg-type]
                    {
                        "protocolVersion": 1,
                        "agentCapabilities": self._agent_capabilities,
                        "agentInfo": self._agent_info,
                    },
                ),
            )
            return
        if method == METHOD_SESSION_NEW:
            cwd = str(body.get("cwd") or ".")
            mcp_servers = list(body.get("mcpServers") or ())
            try:
                session_id = await self._backend.new_session(cwd, mcp_servers)
            except Exception as exc:
                await self._send(stream, make_error(request_id, ERR_INTERNAL, str(exc)))  # type: ignore[arg-type]
                return
            await self._send(stream, make_result(request_id, {"sessionId": session_id}))  # type: ignore[arg-type]
            return
        if method == METHOD_SESSION_LOAD:
            load_session = getattr(self._backend, "load_session", None)
            if not self._agent_capabilities.get("loadSession") or not callable(load_session):
                err_payload = make_error(
                    request_id,  # type: ignore[arg-type]
                    ERR_METHOD_NOT_FOUND,
                    "Session loading is not supported",
                )
                await self._send(stream, err_payload)
                return
            session_id = str(body.get("sessionId") or "")
            cwd = str(body.get("cwd") or ".")
            mcp_servers = list(body.get("mcpServers") or ())
            try:
                options = {}
                if self._agent_capabilities.get("corsiHistory"):
                    options["history"] = (body.get("_meta") or {}).get("corsiHistory")
                loaded_id = await load_session(session_id, cwd, mcp_servers, **options)
            except Exception as exc:
                await self._send(stream, make_error(request_id, ERR_INTERNAL, str(exc)))  # type: ignore[arg-type]
                return
            result_payload = make_result(
                request_id,  # type: ignore[arg-type]
                {"sessionId": loaded_id or session_id},
            )
            await self._send(stream, result_payload)
            return
        if method == METHOD_SESSION_CLOSE:
            session_id = str(body.get("sessionId") or "")
            try:
                close_session = getattr(self._backend, "close_session", None)
                if callable(close_session):
                    await close_session(session_id)
                else:
                    await self._backend.cancel(session_id)
            except Exception as exc:
                await self._send(stream, make_error(request_id, ERR_INTERNAL, str(exc)))  # type: ignore[arg-type]
                return
            await self._send(stream, make_result(request_id, {}))  # type: ignore[arg-type]
            return
        if method == METHOD_SESSION_PROMPT:
            session_id = str(body.get("sessionId") or "")
            existing = self._prompt_tasks.get(session_id)
            if existing is not None and not existing.done():
                err_payload = make_error(
                    request_id,  # type: ignore[arg-type]
                    ERR_INVALID_REQUEST,
                    f"Session {session_id} already has an active prompt",
                )
                await self._send(stream, err_payload)
                return
            prompt_blocks = body.get("prompt") or ()
            text = ""
            if isinstance(prompt_blocks, list):
                text = "".join(
                    str(block.get("text") or "")
                    for block in prompt_blocks
                    if isinstance(block, Mapping) and block.get("type") == "text"
                )
            task = asyncio.create_task(self._run_prompt(stream, request_id, session_id, text))  # type: ignore[arg-type]
            self._prompt_tasks[session_id] = task
            return
        await self._send(
            stream,
            make_error(request_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}"),  # type: ignore[arg-type]
        )

    async def _run_prompt(self, stream: StdioStream, request_id: int | str, session_id: str, text: str) -> None:
        async def emit_update(update: Mapping[str, Any]) -> None:
            await self._send(
                stream,
                make_notification(METHOD_SESSION_UPDATE, {"sessionId": session_id, "update": dict(update)}),
            )

        async def request_permission(params: Mapping[str, Any]) -> dict[str, Any]:
            payload = dict(params)
            payload.setdefault("sessionId", session_id)
            return await self._call_client(stream, METHOD_REQUEST_PERMISSION, payload, session_id=session_id)

        try:
            result = await self._backend.prompt(session_id, text, emit_update, request_permission)
            await self._send(stream, make_result(request_id, dict(result)))
        except asyncio.CancelledError:
            with contextlib.suppress(OSError):
                await self._send(stream, make_result(request_id, {"stopReason": "cancelled"}))
            raise
        except Exception as exc:
            await self._send(stream, make_error(request_id, ERR_INTERNAL, str(exc)))
        finally:
            self._prompt_tasks.pop(session_id, None)
