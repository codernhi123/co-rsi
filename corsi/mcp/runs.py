# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only receipts and redacted log tails for the approval-based MCP service."""

from __future__ import annotations

import json
from pathlib import Path

from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

MAX_TAIL_BYTES = 256 * 1024


def log_tail(directory: Path, relative: str, tail_bytes: int) -> str:
    path = directory / relative
    if path.resolve() != path or not path.is_relative_to(directory):
        raise ValueError("Run log escapes run_dir")
    if tail_bytes <= 0 or not path.is_file():
        return ""
    bounded = min(tail_bytes, MAX_TAIL_BYTES)
    with path.open("rb") as stream:
        stream.seek(max(0, path.stat().st_size - bounded))
        raw = stream.read(bounded)
    return redact_text(raw.decode("utf-8", errors="replace"), secrets_from())


def legacy_status(directory: Path, run_id: str, tail_bytes: int):
    path = directory / "mcp-run.json"
    if path.is_symlink():
        raise ValueError("Invalid legacy run receipt")
    receipt = json.loads(path.read_text(encoding="utf-8"))
    if receipt.get("run_id") != run_id:
        raise ValueError("Run metadata id mismatch")
    code = receipt.get("exit_code")
    # A PID in old metadata alone cannot identify a live process.
    status = "unknown"
    if code is not None:
        status = "stopped" if receipt.get("stop_requested") else ("completed" if code == 0 else "failed")
    return dict(
        status=status,
        run_id=run_id,
        destination=str(directory),
        exit_code=code,
        log_tail=log_tail(directory, "mcp-run.log", tail_bytes),
        read_only=True,
    )
