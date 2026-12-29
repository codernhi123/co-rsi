# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Cross-Harness MCP JSON-RPC service adapters for interactive benchmarks and worker history."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from corsi.contracts.environment import EnvironmentHandle, ToolCallEndpoint
from corsi.report import records
from corsi.substrate.acp.jsonrpc import (
    ERR_INVALID_PARAMS,
    ERR_METHOD_NOT_FOUND,
    make_error,
    make_result,
)

ToolDispatcherFn = Callable[[str, Mapping[str, Any]], Awaitable[Any]]


class BenchmarkMCPAdapter:
    """Wrap a Benchmark InteractiveEnvironment handle as a JSON-RPC MCP server handler."""

    def __init__(
        self,
        handle: EnvironmentHandle,
        *,
        dispatcher: ToolDispatcherFn | None = None,
        server_name: str = "corsi-benchmark",
    ) -> None:
        self.handle = handle
        self.endpoint: ToolCallEndpoint = handle.endpoint
        self._dispatcher = dispatcher
        self.server_name = server_name
        self._tool_names = frozenset(str(schema.get("name", "")) for schema in self.endpoint.tools)

    async def _dispatch_http(self, name: str, arguments: Mapping[str, Any]) -> Any:
        import urllib.error
        import urllib.request

        def _post() -> Any:
            body = json.dumps({"name": name, "arguments": dict(arguments)}).encode("utf-8")
            req = urllib.request.Request(
                self.endpoint.url,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {self.endpoint.token}",
                },
                method="POST",
            )
            # Bypass ambient HTTP(S)_PROXY so loopback ToolCallEndpoint requests never leave host.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(req, timeout=self.endpoint.timeout) as resp:  # noqa: S310
                    payload = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                return {"isError": True, "error": f"HTTP {exc.code}: {detail}"}
            if isinstance(payload, Mapping) and "output" in payload and len(payload) == 1:
                return payload["output"]
            return payload

        return await asyncio.to_thread(_post)

    async def handle_jsonrpc(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """Handle one MCP JSON-RPC 2.0 request over HostMcpPipeBridge or stdio."""
        if "id" not in message:
            return None
        request_id = message.get("id")
        method = str(message.get("method") or "")
        params = message.get("params")
        body = params if isinstance(params, Mapping) else {}

        if method == "initialize":
            return make_result(
                request_id,  # type: ignore[arg-type]
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.server_name, "version": "0.1.0"},
                },
            )
        if method == "tools/list":
            tools = [
                {
                    "name": schema.get("name", ""),
                    "description": schema.get("description", ""),
                    "inputSchema": schema.get("parameters", {"type": "object", "properties": {}}),
                }
                for schema in self.endpoint.tools
            ]
            return make_result(request_id, {"tools": tools})  # type: ignore[arg-type]
        if method == "tools/call":
            name = str(body.get("name") or "")
            if name not in self._tool_names:
                return make_error(
                    request_id,  # type: ignore[arg-type]
                    ERR_INVALID_PARAMS,
                    f"Unknown benchmark tool: {name}",
                )
            raw_args = body.get("arguments")
            arguments = raw_args if isinstance(raw_args, Mapping) else {}
            if self._dispatcher is not None:
                output = await self._dispatcher(name, arguments)
            else:
                output = await self._dispatch_http(name, arguments)
            text = output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)
            return make_result(request_id, {"content": [{"type": "text", "text": text}]})  # type: ignore[arg-type]
        return make_error(request_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")  # type: ignore[arg-type]


_HIDDEN_SPLITS = frozenset(("val", "validation", "test"))
_HIDDEN_KINDS = frozenset(("val_score", "validation_score", "test_score"))
_HIDDEN_VAL_KEYS = frozenset(("val_score", "val_scores", "val_metrics", "val_task_scores"))


def _is_val_event(event: Mapping[str, Any]) -> bool:
    for field in ("purpose", "split"):
        if str(event.get(field) or "").lower() in _HIDDEN_SPLITS:
            return True
    if str(event.get("kind") or "").lower() in _HIDDEN_KINDS:
        return True
    eval_id = str(event.get("evaluation_id") or "").lower()
    if any(token in eval_id for token in (":val:", ":test:")) or eval_id.endswith((":val", ":test")):
        return True
    metadata = event.get("metadata")
    if isinstance(metadata, Mapping):
        for field in ("purpose", "split"):
            if str(metadata.get(field) or "").lower() in _HIDDEN_SPLITS:
                return True
    return False


def _strip_val_payload(value: Any) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if key in _HIDDEN_VAL_KEYS:
                continue
            if key == "gate_summary":
                if isinstance(item, Mapping):
                    cleaned[key] = {
                        gk: _strip_val_payload(gv) for gk, gv in item.items() if gk != "reason"
                    }
                continue
            cleaned[key] = _strip_val_payload(item)
        return cleaned
    if isinstance(value, list):
        return [_strip_val_payload(item) for item in value]
    if isinstance(value, tuple):
        return [_strip_val_payload(item) for item in value]
    return value


def _filter_history_page(page: Mapping[str, Any], *, allow_val: bool) -> dict[str, Any]:
    if allow_val:
        return dict(page)
    filtered_events = [
        _strip_val_payload(ev)
        for ev in page.get("events", ())
        if isinstance(ev, Mapping) and not _is_val_event(ev)
    ]
    result = dict(page)
    result["events"] = filtered_events
    return result


class WorkerHistoryMCP:
    """Expose read-only paginated evolution history records to any ACP Worker."""

    def __init__(
        self,
        run_dir: str | Path,
        *,
        server_name: str = "corsi-worker-history",
        allow_val: bool = False,
    ) -> None:
        self.run_dir = Path(run_dir).resolve()
        self.server_name = server_name
        self.allow_val = allow_val

    async def handle_jsonrpc(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """Handle one MCP JSON-RPC 2.0 request querying paginated archive slices."""
        if "id" not in message:
            return None
        request_id = message.get("id")
        method = str(message.get("method") or "")
        params = message.get("params")
        body = params if isinstance(params, Mapping) else {}

        if method == "initialize":
            return make_result(
                request_id,  # type: ignore[arg-type]
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.server_name, "version": "0.1.0"},
                },
            )
        if method == "tools/list":
            return make_result(
                request_id,  # type: ignore[arg-type]
                {
                    "tools": [
                        {
                            "name": "history_list",
                            "description": "Read paginated read-only evolution archive records.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "stream": {"type": "string", "default": "archive"},
                                    "limit": {"type": "integer", "default": 50},
                                    "cursor": {"type": "object"},
                                },
                            },
                        },
                        {
                            "name": "history_summary",
                            "description": "Return a concise summary of recent evolution records.",
                            "inputSchema": {"type": "object", "properties": {"limit": {"type": "integer"}}},
                        },
                    ]
                },
            )
        if method == "tools/call":
            name = str(body.get("name") or "")
            raw_args = body.get("arguments")
            arguments = raw_args if isinstance(raw_args, Mapping) else {}
            if name == "history_list":
                try:
                    stream = str(arguments.get("stream") or "archive")
                    limit = int(arguments.get("limit") or 50)
                    cursor = arguments.get("cursor")
                    page = records.page(
                        self.run_dir,
                        stream=stream,
                        cursor=dict(cursor) if isinstance(cursor, Mapping) else None,
                        limit=limit,
                    )
                except (ValueError, TypeError, OSError) as exc:
                    return make_error(request_id, ERR_INVALID_PARAMS, str(exc))  # type: ignore[arg-type]
                filtered = _filter_history_page(page, allow_val=self.allow_val)
                return make_result(
                    request_id,  # type: ignore[arg-type]
                    {"content": [{"type": "text", "text": json.dumps(filtered, ensure_ascii=False)}]},
                )
            if name == "history_summary":
                try:
                    limit = int(arguments.get("limit") or 20)
                    page = records.page(self.run_dir, stream="archive", limit=limit)
                except (ValueError, TypeError, OSError) as exc:
                    return make_error(request_id, ERR_INVALID_PARAMS, str(exc))  # type: ignore[arg-type]
                filtered = _filter_history_page(page, allow_val=self.allow_val)
                summary = {
                    "count": len(filtered.get("events", ())),
                    "has_more": bool(filtered.get("has_more")),
                    "record_ids": [ev.get("record_id") for ev in filtered.get("events", ())],
                }
                return make_result(
                    request_id,  # type: ignore[arg-type]
                    {"content": [{"type": "text", "text": json.dumps(summary, ensure_ascii=False)}]},
                )
            return make_error(request_id, ERR_INVALID_PARAMS, f"Unknown history tool: {name}")  # type: ignore[arg-type]
        return make_error(request_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")  # type: ignore[arg-type]


class StageToolsMCP:
    """Expose authorized stage Benchmark tools and ``platform_checkpoint`` as stdio MCP."""

    def __init__(self, endpoint: str | Path, *, server_name: str = "corsi_stage") -> None:
        self.endpoint = str(endpoint)
        self.server_name = server_name

    async def handle_jsonrpc(self, message: Mapping[str, Any]) -> dict[str, Any] | None:
        """Handle one MCP JSON-RPC 2.0 request relayed to the owning stage Unix socket."""
        if "id" not in message:
            return None
        request_id = message.get("id")
        method = str(message.get("method") or "")
        params = message.get("params")
        body = params if isinstance(params, Mapping) else {}
        if method == "initialize":
            protocol_version = str(body.get("protocolVersion") or "2024-11-05")
            return make_result(
                request_id,  # type: ignore[arg-type]
                {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": self.server_name, "version": "1"},
                },
            )
        if method == "ping":
            return make_result(request_id, {})  # type: ignore[arg-type]
        if method in ("tools/list", "tools/call"):
            from corsi.adapters.worker.agentic.tool_relay import exchange

            try:
                result = await asyncio.to_thread(exchange, self.endpoint, dict(message))
            except (OSError, ValueError, KeyError) as exc:
                return make_error(request_id, ERR_INVALID_PARAMS, str(exc))  # type: ignore[arg-type]
            if isinstance(result, Mapping) and "error" in result:
                err = result["error"]
                if isinstance(err, Mapping):
                    code = err.get("code", ERR_INVALID_PARAMS)
                    msg = str(err.get("message") or err)
                else:
                    code = ERR_INVALID_PARAMS
                    msg = str(err)
                return make_error(request_id, code, msg)  # type: ignore[arg-type]
            return make_result(request_id, result)  # type: ignore[arg-type]
        return make_error(request_id, ERR_METHOD_NOT_FOUND, f"Method not found: {method}")  # type: ignore[arg-type]


async def _serve_jsonrpc_stdio(handler: Callable[[Mapping[str, Any]], Awaitable[dict[str, Any] | None]]) -> int:
    import sys

    from corsi.substrate.acp.jsonrpc import ERR_PARSE, JsonRpcError, decode_line, encode_message

    while True:
        raw = await asyncio.to_thread(sys.stdin.buffer.readline)
        if not raw:
            return 0
        try:
            kind, message = decode_line(raw)
        except JsonRpcError as exc:
            sys.stdout.buffer.write(encode_message(make_error("unknown", exc.code or ERR_PARSE, exc.message)))
            sys.stdout.buffer.flush()
            continue
        if kind != "message":
            continue
        try:
            response = await handler(message)
        except Exception as exc:
            req_id = message.get("id")
            if req_id is None:
                continue
            response = make_error(req_id, ERR_INVALID_PARAMS, str(exc))  # type: ignore[arg-type]
        if response is not None:
            sys.stdout.buffer.write(encode_message(response))
            sys.stdout.buffer.flush()


def main(argv: list[str] | None = None) -> int:
    """Stdio CLI entrypoint for host-mode WorkerHistoryMCP, BenchmarkMCPAdapter, and StageToolsMCP."""
    import argparse

    parser = argparse.ArgumentParser(prog="corsi-mcp-services")
    sub = parser.add_subparsers(dest="service", required=True)
    hist = sub.add_parser("worker-history")
    hist.add_argument("run_dir", type=Path)
    bench = sub.add_parser("benchmark-http")
    bench.add_argument("--endpoint-file", type=Path, required=True)
    stage = sub.add_parser("stage-tools")
    stage.add_argument("endpoint", type=Path)
    args = parser.parse_args(argv)
    if args.service == "worker-history":
        adapter: WorkerHistoryMCP | BenchmarkMCPAdapter | StageToolsMCP = WorkerHistoryMCP(args.run_dir)
    elif args.service == "stage-tools":
        adapter = StageToolsMCP(args.endpoint)
    else:
        data = json.loads(args.endpoint_file.read_text(encoding="utf-8"))
        endpoint = ToolCallEndpoint(
            url=str(data["url"]),
            token=str(data["token"]),
            tools=tuple(data.get("tools") or ()),
            timeout=float(data.get("timeout", 30.0)),
        )
        handle = EnvironmentHandle(endpoint=endpoint)
        adapter = BenchmarkMCPAdapter(handle, server_name=str(data.get("server_name") or "corsi-benchmark"))
    return asyncio.run(_serve_jsonrpc_stdio(adapter.handle_jsonrpc))


if __name__ == "__main__":
    raise SystemExit(main())
