# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Thin FastMCP stdio server entrypoint for corsi-mcp."""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from corsi.contracts.acp import ToolSideEffect
from corsi.mcp.tools import CorsiMcpService


class _ProposalServer(FastMCP):
    """FastMCP normally drops extra fields. Reject obsolete confirmation flags explicitly."""

    async def call_tool(self, name, arguments):
        if name.startswith("run_") and {"confirmed", "confirmed_sha256", "confirm", "host_auth_ack"} & arguments.keys():
            raise ValueError("MCP 不接受执行授权，请在独立版 Lab 中核对确认卡")
        return await super().call_tool(name, arguments)


def _tool_annotations(spec) -> ToolAnnotations:
    return ToolAnnotations(
        readOnlyHint=spec.side_effect == ToolSideEffect.READ_ONLY,
        destructiveHint=spec.side_effect == ToolSideEffect.EXECUTE_RUN,
    )


def build_mcp_server(service: CorsiMcpService | None = None) -> FastMCP:
    """Create a FastMCP server exposing CorsiMcpService tools over MCP."""
    svc = service or CorsiMcpService()
    specs = {spec.name: spec for spec in svc.tool_specs()}
    server = _ProposalServer("corsi-mcp")

    def _meta(name: str) -> dict[str, Any]:
        spec = specs[name]
        return {
            "name": spec.name,
            "description": spec.description,
            "annotations": _tool_annotations(spec),
            "meta": {"corsi/approvalRequired": True} if name in ("run_start", "run_stop", "run_resume") else None,
        }

    @server.tool(**_meta("catalog_list_examples"))
    async def catalog_list_examples(distribution: str | None = None, maturity: str | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(svc.catalog_list_examples, distribution=distribution, maturity=maturity)

    @server.tool(**_meta("catalog_get_example"))
    async def catalog_get_example(name: str) -> dict[str, Any]:
        return await asyncio.to_thread(svc.catalog_get_example, name)

    @server.tool(**_meta("recipe_read"))
    async def recipe_read(path: str) -> dict[str, Any]:
        return await asyncio.to_thread(svc.recipe_read, path)

    @server.tool(**_meta("recipe_plan"))
    async def recipe_plan(path: str) -> dict[str, Any]:
        return await asyncio.to_thread(svc.recipe_plan, path)

    @server.tool(**_meta("doctor_check"))
    async def doctor_check(config: str | None = None, offline: bool = False) -> dict[str, Any]:
        return await asyncio.to_thread(svc.doctor_check, config=config, offline=offline)

    @server.tool(**_meta("report_read_records"))
    async def report_read_records(
        run_dir: str,
        stream: str = "archive",
        cursor: dict[str, Any] | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(svc.report_read_records, run_dir, stream=stream, cursor=cursor, limit=limit)

    @server.tool(**_meta("recipe_patch"))
    async def recipe_patch(
        path: str,
        expected_sha256: str,
        content: str | None = None,
        patch: dict[str, Any] | None = None,
        validate: bool = True,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            svc.recipe_patch,
            path,
            expected_sha256=expected_sha256,
            content=content,
            patch=patch,
            validate=validate,
        )

    @server.tool(**_meta("run_prepare"))
    async def run_prepare(
        path: str,
        destination: str,
        expected_sha256: str | None = None,
        offline: bool = False,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            svc.run_prepare,
            path,
            destination,
            expected_sha256=expected_sha256,
            offline=offline,
        )

    @server.tool(**_meta("run_start"))
    async def run_start(
        path: str,
        destination: str,
        expected_sha256: str | None = None,
        offline: bool = False,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            svc.run_start,
            path,
            destination,
            expected_sha256=expected_sha256,
            offline=offline,
        )

    @server.tool(**_meta("run_status"))
    async def run_status(
        run_id: str,
        run_dir: str | None = None,
        tail_bytes: int = 4096,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(svc.run_status, run_id, run_dir=run_dir, tail_bytes=tail_bytes)

    @server.tool(**_meta("run_stop"))
    async def run_stop(run_id: str, run_dir: str | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(svc.run_stop, run_id, run_dir=run_dir)

    @server.tool(**_meta("run_resume"))
    async def run_resume(run_id: str, run_dir: str | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(svc.run_resume, run_id, run_dir=run_dir)

    return server


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="corsi-mcp", description="Run the CO-RSI MCP stdio server.")
    parser.add_argument("--workspace-root", type=Path, help="Optional root directory for resolving relative paths.")
    parser.add_argument(
        "--smoke-max-attempts",
        type=int,
        default=1,
        help="Loop count warning threshold for previews only. All runs require human approval.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Start the CO-RSI MCP stdio server."""
    args = _parse_args(argv)
    service = CorsiMcpService(
        workspace_root=args.workspace_root,
        smoke_max_attempts=args.smoke_max_attempts,
    )
    server = build_mcp_server(service)
    server.run(transport="stdio")
    return 0
