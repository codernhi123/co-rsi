# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline tests for BenchmarkMCPAdapter and WorkerHistoryMCP."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from corsi.adapters.shared.mcp_services import BenchmarkMCPAdapter, WorkerHistoryMCP
from corsi.contracts.environment import EnvironmentHandle, ToolCallEndpoint


@pytest.mark.unit
def test_benchmark_mcp_adapter_lists_and_dispatches_tools():
    endpoint = ToolCallEndpoint(
        url="http://127.0.0.1:9999/exec",
        token="tok-demo",
        timeout=5.0,
        tools=(
            {
                "name": "step_env",
                "description": "Execute one environment step.",
                "parameters": {"type": "object", "properties": {"action": {"type": "string"}}},
            },
        ),
    )
    handle = EnvironmentHandle(endpoint=endpoint, prompt_addon="Use step_env.")

    async def dispatcher(name: str, args):
        return {"tool": name, "ok": True, "action": args.get("action")}

    adapter = BenchmarkMCPAdapter(handle, dispatcher=dispatcher)

    async def scenario():
        init_res = await adapter.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init_res["result"]["serverInfo"]["name"] == "corsi-benchmark"

        listed = await adapter.handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert [t["name"] for t in listed["result"]["tools"]] == ["step_env"]

        called = await adapter.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "step_env", "arguments": {"action": "look"}},
            }
        )
        payload = json.loads(called["result"]["content"][0]["text"])
        assert payload == {"tool": "step_env", "ok": True, "action": "look"}

        unknown = await adapter.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "nope"}}
        )
        assert "error" in unknown

    asyncio.run(scenario())


@pytest.mark.unit
def test_worker_history_mcp_reads_paginated_archive(tmp_path: Path):
    run_dir = tmp_path / "run-hist"
    run_dir.mkdir()
    (run_dir / "manifest.json").write_text(json.dumps({"run_id": "run-hist-1"}), encoding="utf-8")
    rows = [
        {"event": {"run_id": "run-hist-1", "record_id": f"r-{i}", "type": "eval"}}
        for i in range(3)
    ]
    (run_dir / "archive.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    svc = WorkerHistoryMCP(run_dir)

    async def scenario():
        listed = await svc.handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert {t["name"] for t in listed["result"]["tools"]} == {"history_list", "history_summary"}

        res = await svc.handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "history_list", "arguments": {"limit": 2}},
            }
        )
        page = json.loads(res["result"]["content"][0]["text"])
        assert [ev["record_id"] for ev in page["events"]] == ["r-0", "r-1"]

        summary_res = await svc.handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "history_summary"}}
        )
        summary = json.loads(summary_res["result"]["content"][0]["text"])
        assert summary["count"] == 3
        assert summary["record_ids"] == ["r-0", "r-1", "r-2"]

    asyncio.run(scenario())
