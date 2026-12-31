# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Subprocess entrypoint for isolated read-only Recipe plan expansion."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any


def _flush_quietly(stream: Any) -> None:
    try:
        stream.flush()
    except (OSError, ValueError):
        pass


def _emit_json_fd(fd: int, payload: dict[str, Any]) -> None:
    data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    view = memoryview(data)
    written = 0
    while written < len(view):
        chunk = os.write(fd, view[written:])
        if chunk <= 0:
            raise OSError("Short write emitting plan JSON")
        written += chunk


def main(argv: list[str] | None = None, *, restore_stdout: bool = True) -> int:
    parser = argparse.ArgumentParser(description="Build a Recipe execution plan in an isolated process.")
    parser.add_argument("--config", required=True, help="Path to the Recipe YAML configuration file.")
    parser.add_argument(
        "--content-stdin",
        action="store_true",
        help="Read raw Recipe YAML content bytes from stdin instead of disk.",
    )
    args = parser.parse_args(argv)

    _flush_quietly(sys.stdout)
    _flush_quietly(sys.stderr)
    saved_stdout_fd = os.dup(1)
    fd_redirected = False
    try:
        # Redirect OS fd 1 -> stderr (fd 2) so os.write(1, ...), C stdout, and child processes
        # cannot corrupt the structured JSON envelope written exclusively to saved_stdout_fd.
        os.dup2(2, 1)
        fd_redirected = True

        config_path = Path(args.config)
        if args.content_stdin:
            raw_content = sys.stdin.buffer.read()
        else:
            raw_content = config_path.read_bytes()
        config_sha256 = hashlib.sha256(raw_content).hexdigest()

        with contextlib.redirect_stdout(sys.stderr):
            from corsi.application.plan import build_plan

            plan = build_plan(config_path, content=raw_content)
            _flush_quietly(sys.stdout)

        payload: dict[str, Any] = {
            "ok": True,
            "plan": plan,
            "config_sha256": config_sha256,
        }
        _emit_json_fd(saved_stdout_fd, payload)
        return 0
    except Exception as exc:  # noqa: BLE001
        _emit_json_fd(
            saved_stdout_fd,
            {
                "ok": False,
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
        return 1
    finally:
        _flush_quietly(sys.stdout)
        _flush_quietly(sys.stderr)
        if fd_redirected and restore_stdout:
            try:
                os.dup2(saved_stdout_fd, 1)
            except OSError:
                pass
        os.close(saved_stdout_fd)


if __name__ == "__main__":
    raise SystemExit(main(restore_stdout=False))
