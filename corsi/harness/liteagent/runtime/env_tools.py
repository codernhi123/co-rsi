# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host-side tool bridge exposing InteractiveEnvironment data-plane endpoints to LiteAgent."""

from __future__ import annotations

import json
import math
from typing import Any

from corsi.contracts.environment import EnvironmentChannelError, validate_tool_schemas


def _make_tool_caller(url: str, token: str, timeout: float, tool_name: str):
    async def _call(args: dict[str, Any], _invocation: Any) -> str:
        import httpx

        # Reject invalid model-supplied JSON before classifying transport errors.
        payload = {"name": tool_name, "arguments": args}
        body = json.dumps(payload, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()
        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                response = await client.post(
                    url,
                    content=body,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                )
        except Exception:
            raise EnvironmentChannelError(f"Interactive environment tool channel unavailable: {tool_name}") from None
        if response.status_code == 400:
            detail = "Invalid tool arguments"
            try:
                body = response.json()
                error_text = body.get("error") if isinstance(body, dict) else None
                if isinstance(error_text, str) and error_text.strip():
                    detail = error_text
            except ValueError:
                pass
            raise ValueError(detail)
        if response.status_code != 200:
            raise EnvironmentChannelError(
                f"Interactive environment tool call failed ({response.status_code}): {tool_name}"
            )
        try:
            payload = response.json()
        except ValueError:
            raise EnvironmentChannelError(f"Invalid interactive environment response: {tool_name}") from None
        if not isinstance(payload, dict) or "output" not in payload:
            raise EnvironmentChannelError(f"Invalid interactive environment response: {tool_name}")
        return str(payload.get("output"))

    return _call


def attach_liteagent_tools(bundle: Any, runtime_tools: dict[str, Any]) -> None:
    """Register environment data-plane tools directly on a LiteAgent WorkspaceBundle."""
    if not isinstance(runtime_tools, dict):
        raise ValueError("runtime_tools must be a mapping")
    url = runtime_tools.get("url")
    token = runtime_tools.get("token")
    timeout = runtime_tools.get("timeout")
    if not isinstance(url, str) or not url.startswith("http://127.0.0.1:"):
        raise ValueError("runtime_tools.url must bind to loopback HTTP")
    if not isinstance(token, str) or not token:
        raise ValueError("runtime_tools.token must be a nonempty string")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("runtime_tools.timeout must be a finite positive number")
    schemas = validate_tool_schemas(runtime_tools.get("tools", ()))
    for schema in schemas:
        name = schema.get("name", "")
        bundle.register_tool(
            schema,
            _make_tool_caller(url, token, float(timeout), name),
            delegable=True,
            extension=True,
        )
