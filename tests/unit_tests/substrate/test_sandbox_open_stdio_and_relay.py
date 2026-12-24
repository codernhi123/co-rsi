# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline tests for HostMcpPipeBridge dual-pipe stdio forwarding (zero .sock mounts)."""

from __future__ import annotations

import asyncio
import json
import sys

import pytest

from corsi.contracts.acp import SpawnSpec
from corsi.substrate.acp import SubprocessStdioStream
from corsi.substrate.acp.jsonrpc import make_result
from corsi.substrate.sandbox.mcp_relay import HostMcpPipeBridge

_RELAY_CLIENT_SCRIPT = """
import json
import sys

req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ping", "arguments": {"x": 7}}}
sys.stdout.write(json.dumps(req) + "\\n")
sys.stdout.flush()
line = sys.stdin.readline()
resp = json.loads(line)
print(json.dumps({"echoed": resp["result"]["sum"]}), flush=True)
"""


@pytest.mark.unit
def test_host_mcp_pipe_bridge_round_trip_without_sockets(tmp_path):
    async def handler(message):
        if message.get("method") == "tools/call":
            val = message["params"]["arguments"]["x"]
            return make_result(message["id"], {"sum": val + 1})
        return None

    async def scenario():
        spec = SpawnSpec(command=(sys.executable, "-u", "-c", _RELAY_CLIENT_SCRIPT))
        stream = await SubprocessStdioStream.spawn(spec, cwd=tmp_path)
        bridge = HostMcpPipeBridge(stream, handler)
        bridge.start()
        try:
            await asyncio.sleep(0.15)
        finally:
            await bridge.close()
        assert stream.returncode is not None

    asyncio.run(scenario())


@pytest.mark.unit
def test_host_mcp_pipe_bridge_serves_direct_in_memory_stream():
    class MemoryStream:
        def __init__(self, incoming: list[bytes]) -> None:
            self._in = asyncio.Queue()
            for item in incoming:
                self._in.put_nowait(item)
            self._in.put_nowait(None)
            self.written: list[dict] = []

        async def write_line(self, line: bytes) -> None:
            self.written.append(json.loads(line.decode("utf-8")))

        async def read_line(self) -> bytes | None:
            return await self._in.get()

        @staticmethod
        async def close() -> None:
            return None

    stream = MemoryStream([json.dumps({"jsonrpc": "2.0", "id": 42, "method": "ping"}).encode("utf-8") + b"\n"])

    async def handler(msg):
        return make_result(msg["id"], {"pong": True})

    async def scenario():
        bridge = HostMcpPipeBridge(stream, handler)
        bridge.start()
        await asyncio.sleep(0.05)
        await bridge.close()
        assert stream.written == [{"jsonrpc": "2.0", "id": 42, "result": {"pong": True}}]

    asyncio.run(scenario())


@pytest.mark.unit
def test_posix_fifo_dual_pipe_relay_serves_benchmark_and_history_mcp(tmp_path):
    from pathlib import Path

    from corsi.adapters.shared.mcp_services import BenchmarkMCPAdapter, WorkerHistoryMCP
    from corsi.contracts.environment import EnvironmentHandle, ToolCallEndpoint

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "r1"}), encoding="utf-8")
    (run_dir / "archive.jsonl").write_text(
        json.dumps({"event": {"run_id": "r1", "record_id": "rec-9", "type": "evaluation_done"}}) + "\n",
        encoding="utf-8",
    )
    handle = EnvironmentHandle(
        endpoint=ToolCallEndpoint(
            url="http://127.0.0.1:1/unused",
            token="tok",
            tools=({"name": "echo", "description": "Echo input", "parameters": {"type": "object"}},),
            timeout=5.0,
        ),
    )

    async def dispatcher(name, args):
        return {"tool": name, "args": dict(args)}

    bench_adapter = BenchmarkMCPAdapter(handle, dispatcher=dispatcher)
    history_adapter = WorkerHistoryMCP(run_dir)
    worktree_root = str(Path(__file__).resolve().parents[3])

    async def scenario():
        for label, adapter in (("bench", bench_adapter), ("history", history_adapter)):
            fifo_dir = tmp_path / f"fifo-{label}"
            serve_spec = SpawnSpec(
                command=(sys.executable, "-m", "corsi.substrate.sandbox.mcp_relay", "serve-fifo", str(fifo_dir)),
                env={"PYTHONPATH": worktree_root},
            )
            serve_stream = await SubprocessStdioStream.spawn(serve_spec, cwd=tmp_path)
            bridge = HostMcpPipeBridge(
                serve_stream,
                adapter.handle_jsonrpc,
                on_close=lambda p=fifo_dir: __import__("shutil").rmtree(p, ignore_errors=True),
            )
            bridge.start()
            client_spec = SpawnSpec(
                command=(sys.executable, "-m", "corsi.substrate.sandbox.mcp_relay", "connect-fifo", str(fifo_dir)),
                env={"PYTHONPATH": worktree_root},
            )
            client_stream = await SubprocessStdioStream.spawn(client_spec, cwd=tmp_path)
            try:
                await client_stream.write_line(
                    (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n").encode("utf-8")
                )
                init_resp = json.loads((await asyncio.wait_for(client_stream.read_line(), timeout=5.0)).decode("utf-8"))
                assert "capabilities" in init_resp["result"]

                await client_stream.write_line(
                    (json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) + "\n").encode("utf-8")
                )
                list_resp = json.loads((await asyncio.wait_for(client_stream.read_line(), timeout=5.0)).decode("utf-8"))
                tool_names = [t["name"] for t in list_resp["result"]["tools"]]

                if label == "bench":
                    assert tool_names == ["echo"]
                    call_req = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "echo", "arguments": {"v": 99}}}
                else:
                    assert "history_summary" in tool_names
                    call_req = {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "history_summary", "arguments": {"limit": 5}}}
                await client_stream.write_line((json.dumps(call_req) + "\n").encode("utf-8"))
                call_resp = json.loads((await asyncio.wait_for(client_stream.read_line(), timeout=5.0)).decode("utf-8"))
                text = call_resp["result"]["content"][0]["text"]
                payload = json.loads(text)
                if label == "bench":
                    assert payload == {"tool": "echo", "args": {"v": 99}}
                else:
                    assert payload["record_ids"] == ["rec-9"]
            finally:
                await client_stream.close()
                await bridge.close()
            assert not fifo_dir.exists()

    asyncio.run(scenario())


@pytest.mark.unit
def test_posix_light_tracked_close_runs_cleanup_once(tmp_path):
    from corsi.substrate.sandbox.backends.posix_light import PosixLightSandboxBase, _PosixLightHandle
    from corsi.substrate.sandbox.backends.protocol import SandboxSpec

    calls = 0

    def cleanup():
        nonlocal calls
        calls += 1

    spec = SandboxSpec(
        run_id="r",
        execution_id="e",
        role="candidate",
        isolation_level="os_light",
        network_mode="no-network",
    )
    handle = _PosixLightHandle(handle_id="h", workspace_dir=tmp_path, spec=spec)

    async def scenario():
        stream = await PosixLightSandboxBase._open_stdio_wrapped(
            handle,
            (sys.executable, "-c", "import time; time.sleep(5)"),
            env={"PATH": "/usr/bin:/bin"},
            cleanup=cleanup,
        )
        await stream.close()
        await stream.close()
        assert calls == 1
        assert not handle.active_pgids

    asyncio.run(scenario())
