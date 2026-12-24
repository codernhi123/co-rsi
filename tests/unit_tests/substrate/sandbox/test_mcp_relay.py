# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for zero-corsi STANDALONE_FIFO_RELAY_SCRIPT and ACPTransport sandbox_pipe wiring."""

from __future__ import annotations

import ast
import asyncio
import json
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from corsi.contracts.acp import McpServerSpec, SpawnSpec
from corsi.harness.transport.acp import ACPTransport
from corsi.substrate.acp import AllowAllPermissionHandler, SubprocessStdioStream
from corsi.substrate.acp.jsonrpc import make_result
from corsi.substrate.sandbox.mcp_relay import STANDALONE_FIFO_RELAY_SCRIPT, HostMcpPipeBridge

_ALLOWED_IMPORTS = frozenset(
    {"os", "sys", "json", "signal", "threading", "time", "pathlib", "contextlib", "argparse"}
)


@pytest.mark.unit
def test_standalone_fifo_relay_script_has_zero_corsi_and_only_allowed_stdlib():
    assert "import corsi" not in STANDALONE_FIFO_RELAY_SCRIPT
    assert "from corsi" not in STANDALONE_FIFO_RELAY_SCRIPT
    tree = ast.parse(STANDALONE_FIFO_RELAY_SCRIPT)
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module.split(".")[0])
    assert imported <= _ALLOWED_IMPORTS
    assert imported == _ALLOWED_IMPORTS


@pytest.mark.unit
def test_standalone_fifo_relay_script_round_trip_and_cleanup_without_pythonpath(tmp_path):
    fifo_dir = tmp_path / "relay"

    async def handler(msg: dict[str, Any]) -> dict[str, Any] | None:
        if msg.get("method") == "ping":
            return make_result(msg["id"], {"pong": msg.get("params", {}).get("n")})
        return None

    async def scenario() -> None:
        clean_env = {"PATH": "/usr/bin:/bin"}
        serve_stream = await SubprocessStdioStream.spawn(
            SpawnSpec(
                command=(sys.executable, "-c", STANDALONE_FIFO_RELAY_SCRIPT, "serve-fifo", str(fifo_dir)),
                env=clean_env,
            ),
            cwd=tmp_path,
        )
        bridge = HostMcpPipeBridge(serve_stream, handler)
        bridge.start()

        client_stream = await SubprocessStdioStream.spawn(
            SpawnSpec(
                command=(sys.executable, "-c", STANDALONE_FIFO_RELAY_SCRIPT, "connect-fifo", str(fifo_dir)),
                env=clean_env,
            ),
            cwd=tmp_path,
        )
        try:
            await client_stream.write_line(
                (json.dumps({"jsonrpc": "2.0", "id": 7, "method": "ping", "params": {"n": 42}}) + "\n").encode("utf-8")
            )
            raw = await asyncio.wait_for(client_stream.read_line(), timeout=5.0)
            assert raw is not None
            resp = json.loads(raw.decode("utf-8"))
            assert resp == {"jsonrpc": "2.0", "id": 7, "result": {"pong": 42}}

            # Verify fifo_ready event was emitted on serve-fifo stderr.
            ready_lines = [line for line in serve_stream.stderr_tail.splitlines() if line.strip()]
            assert any(json.loads(line).get("event") == "fifo_ready" for line in ready_lines)
        finally:
            await client_stream.close()
            await bridge.close()

        assert not fifo_dir.exists()

    asyncio.run(scenario())


@pytest.mark.unit
def test_standalone_fifo_relay_script_sigterm_cleans_up_fifo_dir(tmp_path):
    fifo_dir = tmp_path / "relay-sigterm"
    proc = subprocess.Popen(
        [sys.executable, "-c", STANDALONE_FIFO_RELAY_SCRIPT, "serve-fifo", str(fifo_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={"PATH": "/usr/bin:/bin"},
    )
    try:
        assert proc.stderr is not None
        ready_line = proc.stderr.readline().decode("utf-8")
        event = json.loads(ready_line)
        assert event == {"event": "fifo_ready", "dir": str(fifo_dir)}
        assert (fifo_dir / "c2h.fifo").exists()
        assert (fifo_dir / "h2c.fifo").exists()

        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5.0)
        assert not fifo_dir.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)


@pytest.mark.unit
def test_acp_transport_sandbox_pipe_uses_standalone_script_not_module(tmp_path):
    recorded_cmds: list[tuple[str, ...]] = []
    recorded_mcp_servers: list[dict[str, Any]] = []

    class FakeAcpStream:
        def __init__(self) -> None:
            self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()

        async def write_line(self, line: bytes) -> None:
            msg = json.loads(line.decode("utf-8"))
            method = msg.get("method")
            req_id = msg.get("id")
            if method == "initialize":
                await self._queue.put(
                    (
                        json.dumps(
                            {
                                "jsonrpc": "2.0",
                                "id": req_id,
                                "result": {"protocolVersion": 1, "agentCapabilities": {}},
                            }
                        )
                        + "\n"
                    ).encode("utf-8")
                )
            elif method == "session/new":
                recorded_mcp_servers.extend(msg["params"].get("mcpServers", []))
                await self._queue.put(
                    (json.dumps({"jsonrpc": "2.0", "id": req_id, "result": {"sessionId": "s-1"}}) + "\n").encode(
                        "utf-8"
                    )
                )

        async def read_line(self) -> bytes | None:
            return await self._queue.get()

        async def close(self) -> None:
            await self._queue.put(None)

    class FakePipeStream:
        async def write_line(self, _line: bytes) -> None:
            return None

        async def read_line(self) -> bytes | None:
            await asyncio.sleep(3600)
            return None

        async def close(self) -> None:
            return None

    class FakeBackend:
        async def open_stdio(self, _handle_id: str, argv: tuple[str, ...], *, env: dict[str, str] | None = None):
            del env
            recorded_cmds.append(tuple(argv))
            if len(recorded_cmds) == 1:
                return FakeAcpStream()
            return FakePipeStream()

    async def dummy_handler(_msg: dict[str, Any]) -> None:
        return None

    async def scenario() -> None:
        for spec_cmd, expected_py in (((), "python3"), (("custom-py",), "custom-py")):
            recorded_cmds.clear()
            recorded_mcp_servers.clear()
            session = await ACPTransport().open_session(
                SpawnSpec(command=("fake-agent",)),
                cwd=Path("/workspace"),
                sandbox=(FakeBackend(), "h-1"),
                mcp_servers=(
                    McpServerSpec(
                        name="bench",
                        transport="sandbox_pipe",
                        command=spec_cmd,
                        host_handler=dummy_handler,
                    ),
                ),
                permission_handler=AllowAllPermissionHandler(),
            )
            try:
                assert len(recorded_cmds) == 2
                serve_cmd = recorded_cmds[1]
                assert serve_cmd[0] == expected_py
                assert serve_cmd[1] == "-c"
                assert serve_cmd[2] == STANDALONE_FIFO_RELAY_SCRIPT
                assert serve_cmd[3] == "serve-fifo"
                assert "corsi.substrate.sandbox.mcp_relay" not in serve_cmd

                assert len(recorded_mcp_servers) == 1
                entry = recorded_mcp_servers[0]
                assert entry["command"] == expected_py
                assert entry["args"][0] == "-c"
                assert entry["args"][1] == STANDALONE_FIFO_RELAY_SCRIPT
                assert entry["args"][2] == "connect-fifo"
                assert entry["args"][3] == serve_cmd[4]
                assert "corsi.substrate.sandbox.mcp_relay" not in entry["args"]
            finally:
                await session.close()

    asyncio.run(scenario())
