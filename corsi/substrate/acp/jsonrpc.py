# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pure JSON-RPC 2.0 NDJSON codec and ACP message helpers."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from corsi.contracts.acp import AgentEvent

JSONRPC_VERSION = "2.0"

ERR_PARSE = -32700
ERR_INVALID_REQUEST = -32600
ERR_METHOD_NOT_FOUND = -32601
ERR_INVALID_PARAMS = -32602
ERR_INTERNAL = -32603

METHOD_INITIALIZE = "initialize"
METHOD_SESSION_NEW = "session/new"
METHOD_SESSION_LOAD = "session/load"
METHOD_SESSION_PROMPT = "session/prompt"
METHOD_SESSION_UPDATE = "session/update"
METHOD_SESSION_CANCEL = "session/cancel"
METHOD_SESSION_CLOSE = "session/close"
METHOD_REQUEST_PERMISSION = "session/request_permission"

_UPDATE_KIND_MAP: dict[str, str] = {
    "agent_thought_chunk": "thought",
    "thought": "thought",
    "plan": "plan",
    "tool_call": "tool_call",
    "tool_call_update": "tool_result",
    "tool_result": "tool_result",
    "agent_message_chunk": "message",
    "message": "message",
    "usage_update": "usage",
    "session_info_update": "status",
}


class JsonRpcError(RuntimeError):
    """Structured JSON-RPC 2.0 protocol error."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"JSON-RPC error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


def encode_message(payload: Mapping[str, Any]) -> bytes:
    """Encode a JSON-RPC message as a single UTF-8 NDJSON line."""
    return (json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")


def decode_line(line: bytes) -> tuple[str, Any]:
    """Decode one NDJSON line, separating empty lines and non-JSON stdout noise."""
    text = line.decode("utf-8", errors="replace").strip()
    if not text:
        return ("empty", None)
    if not text.startswith("{"):
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return ("noise", text)
            if isinstance(parsed, list):
                raise JsonRpcError(ERR_INVALID_REQUEST, "JSON-RPC batching is forbidden in ACP")
        return ("noise", text)
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return ("noise", text)
    if not isinstance(obj, dict):
        raise JsonRpcError(ERR_INVALID_REQUEST, "JSON-RPC message must be an object")
    if obj.get("jsonrpc") != JSONRPC_VERSION:
        raise JsonRpcError(ERR_INVALID_REQUEST, "JSON-RPC version must be '2.0'")
    if "id" in obj:
        req_id = obj.get("id")
        if req_id is None:
            raise JsonRpcError(ERR_INVALID_REQUEST, "JSON-RPC null id is forbidden")
        if isinstance(req_id, bool) or not isinstance(req_id, (int, str)):
            raise JsonRpcError(ERR_INVALID_REQUEST, "JSON-RPC id must be a string or integer")
    return ("message", obj)


def make_request(request_id: int | str, method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 request envelope."""
    envelope: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "id": request_id, "method": method}
    if params is not None:
        envelope["params"] = dict(params)
    return envelope


def make_notification(method: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 notification envelope."""
    envelope: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "method": method}
    if params is not None:
        envelope["params"] = dict(params)
    return envelope


def make_result(request_id: int | str, result: Any) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 success response envelope."""
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def make_error(request_id: int | str, code: int, message: str, data: Any = None) -> dict[str, Any]:
    """Build a JSON-RPC 2.0 error response envelope."""
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "error": err}


def normalize_session_update(params: Mapping[str, Any], *, step_id: str, timestamp: float) -> AgentEvent:
    """Normalize an ACP session/update payload into a typed AgentEvent."""
    update = params.get("update")
    body = update if isinstance(update, Mapping) else params
    raw_kind = str(body.get("sessionUpdate") or body.get("kind") or "")
    kind = _UPDATE_KIND_MAP.get(raw_kind, "warning")
    return AgentEvent(kind=kind, payload=dict(body), timestamp=timestamp, step_id=step_id)  # type: ignore[arg-type]


def extract_text_from_update(event: AgentEvent) -> str:
    """Extract displayable assistant text from a normalized message AgentEvent."""
    if event.kind != "message":
        return ""
    content = event.payload.get("content")
    if isinstance(content, Mapping):
        text = content.get("text")
        return text if isinstance(text, str) else ""
    if isinstance(content, str):
        return content
    text = event.payload.get("text")
    return text if isinstance(text, str) else ""
