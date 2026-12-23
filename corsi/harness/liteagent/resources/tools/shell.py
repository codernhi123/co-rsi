# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run a command through the framework's managed process supervisor."""

import asyncio
import json
import logging
import math
import os
import shlex
import tempfile
from pathlib import Path

from corsi.substrate.process.supervision import ProcessRun
from corsi.substrate.sandbox.terminal_session import TerminalSession

_logger = logging.getLogger(__name__)
_OUTPUT_LIMIT = 32768

TOOLS = [
    {
        "name": "shell",
        "description": "Run a task command and report its exit status and bounded combined output.",
        "parameters": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Script for the platform shell."},
                "cwd": {
                    "type": "string",
                    "description": (
                        "Working directory, relative to the task directory by default (in persistent shell mode, "
                        "omitting cwd stays in the session's current directory; passing cwd explicitly switches "
                        "to that directory)."
                    ),
                },
                "timeout": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": "Time limit in seconds. Defaults to 60.",
                },
                "no_change_timeout": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "description": (
                        "Optional idle timeout in seconds when stdout/stderr stop growing "
                        "(persistent shell mode only)."
                    ),
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        },
    },
]


def _arguments(command):
    if os.name == "nt":
        raise RuntimeError("Pure native Windows is unsupported; run CO-RSI inside WSL2 + Docker")
    return ["/bin/sh", "-c", command]


class PersistentShell:
    """Manage a lazy tmux-backed terminal session for LiteAgent shell calls."""

    def __init__(self, working_dir: Path) -> None:
        self._working_dir = Path(working_dir).resolve()
        self._tmpdir: tempfile.TemporaryDirectory[str] | None = None
        self._session: TerminalSession | None = None

    def __enter__(self) -> "PersistentShell":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    async def execute(
        self,
        command: str,
        work: Path,
        command_id: str,
        *,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
        explicit_cwd: bool = False,
    ) -> str:
        if os.name == "nt":
            raise RuntimeError("Pure native Windows is unsupported; run CO-RSI inside WSL2 + Docker")
        if self._session is None:
            self._tmpdir = tempfile.TemporaryDirectory(prefix="corsi-liteagent-tmux-")
            self._session = TerminalSession(Path(self._tmpdir.name), env=os.environ.copy())
            await self._session.exec(
                ["cd", str(self._working_dir)],
                command_id=f"{command_id}-init-cwd",
                timeout_sec=5.0,
            )

        effective_cmd = command
        if explicit_cwd:
            effective_cmd = f"cd {shlex.quote(str(work))} && {command}"

        result = await self._session.exec(
            effective_cmd,
            command_id=command_id,
            timeout_sec=timeout_sec,
            no_change_timeout_sec=no_change_timeout_sec,
        )
        if result.stdout and result.stderr:
            combined = f"{result.stdout}\n{result.stderr}"
        else:
            combined = result.stdout or result.stderr
        encoded = combined.encode("utf-8", errors="replace")
        truncated = len(encoded) > _OUTPUT_LIMIT
        bounded_output = encoded[:_OUTPUT_LIMIT].decode("utf-8", errors="replace")
        return json.dumps(
            {
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "truncated": truncated,
                "output": bounded_output,
            },
            ensure_ascii=False,
        )

    def close(self) -> None:
        session = self._session
        self._session = None
        if session is not None:
            try:
                session.close()
            except Exception as exc:
                _logger.debug("Ignoring persistent shell close error: %s", exc)
        tmpdir = self._tmpdir
        self._tmpdir = None
        if tmpdir is not None:
            try:
                tmpdir.cleanup()
            except OSError as exc:
                _logger.debug("Ignoring persistent shell tmpdir cleanup error: %s", exc)

    async def aclose(self) -> None:
        await asyncio.to_thread(self.close)


async def shell(args, invocation):
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("Supply a shell command")
    seconds = args.get("timeout", 60)
    if isinstance(seconds, bool) or not isinstance(seconds, (float, int)):
        raise ValueError("Shell timeout must be a number")
    if not 0 < seconds < math.inf:
        raise ValueError("Shell timeout must be positive and finite")
    no_change_timeout = args.get("no_change_timeout")
    if no_change_timeout is not None:
        if isinstance(no_change_timeout, bool) or not isinstance(no_change_timeout, (float, int)):
            raise ValueError("Shell no_change_timeout must be a number")
        if not 0 < no_change_timeout < math.inf:
            raise ValueError("Shell no_change_timeout must be positive and finite")
    explicit_cwd = "cwd" in args and args["cwd"] is not None
    cwd = args["cwd"] if explicit_cwd else "."
    if not isinstance(cwd, str) or not cwd:
        raise ValueError("Supply a valid shell working directory")
    work = (invocation.context.working_dir / cwd).resolve(strict=True)
    persistent = getattr(invocation.context, "persistent_shell", None)
    if persistent is not None:
        return await persistent.execute(
            command,
            work,
            invocation.id,
            timeout_sec=seconds,
            no_change_timeout_sec=no_change_timeout,
            explicit_cwd=explicit_cwd,
        )
    if no_change_timeout is not None:
        raise ValueError("no_change_timeout requires persistent_shell mode")
    process = ProcessRun()
    expired = False
    try:
        await process.execute(
            _arguments(command),
            b"",
            cwd=work,
            env=os.environ.copy(),
            timeout=seconds,
            merge_stderr=True,
            output_limit=_OUTPUT_LIMIT,
        )
    except TimeoutError:
        expired = True
    if process.cleanup_error:
        raise RuntimeError(f"Shell cleanup failed: {process.cleanup_error}")
    return json.dumps(
        {
            "exit_code": process.process.returncode,
            "timed_out": expired,
            "truncated": process.stdout_truncated,
            "output": process.stdout.decode("utf-8", errors="replace"),
        },
        ensure_ascii=False,
    )
