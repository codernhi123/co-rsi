# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Host-side MCP bridge over a second SandboxBackend.open_stdio() pipe (zero .sock mounts)."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

from corsi.contracts.acp import StdioStream
from corsi.substrate.acp.jsonrpc import (
    ERR_INTERNAL,
    decode_line,
    encode_message,
    make_error,
)

McpJsonRpcHandler = Callable[[Mapping[str, Any]], Awaitable[Mapping[str, Any] | None]]
_CHUNK_SIZE = 65536


class _RelayTerminated(BaseException):
    """Internal signal exception used to exit the FIFO relay cleanly on SIGTERM."""


def _fifo_logger() -> logging.Logger:
    logger = logging.getLogger("corsi.substrate.sandbox.mcp_relay")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    return logger

# Self-contained pure-stdlib POSIX FIFO relay executed inside sandboxes via
# `python3 -c` so target containers never need this package installed.
STANDALONE_FIFO_RELAY_SCRIPT = """\
import argparse
import contextlib
import json
import os
import pathlib
import signal
import sys
import threading
import time

_CHUNK_SIZE = 65536


def _write_all(fd, data):
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        written = os.write(fd, view[offset:])
        if written <= 0:
            raise BrokenPipeError("Short write in FIFO relay")
        offset += written


def _pump_fds(src_fd, dst_fd, close_dst_on_eof=False):
    try:
        while True:
            chunk = os.read(src_fd, _CHUNK_SIZE)
            if not chunk:
                return
            _write_all(dst_fd, chunk)
    except OSError:
        return
    finally:
        if close_dst_on_eof:
            with contextlib.suppress(OSError):
                os.close(dst_fd)


def _cleanup_fifo_dir(fifo_dir):
    for name in ("c2h.fifo", "h2c.fifo"):
        with contextlib.suppress(OSError):
            (fifo_dir / name).unlink()
    with contextlib.suppress(OSError):
        fifo_dir.rmdir()


def _serve_fifo(fifo_dir):
    c2h = fifo_dir / "c2h.fifo"
    h2c = fifo_dir / "h2c.fifo"
    fifo_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(fifo_dir, 0o700)
    for path in (c2h, h2c):
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        os.mkfifo(path, 0o600)

    def _on_signal(_signum, _frame):
        _cleanup_fifo_dir(fifo_dir)
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _on_signal)
    c2h_fd = None
    h2c_fd = None
    try:
        sys.stderr.write(json.dumps({"event": "fifo_ready", "dir": str(fifo_dir)}) + "\\n")
        sys.stderr.flush()
        # Symmetric open order with _connect_fifo prevents FIFO open deadlock.
        c2h_fd = os.open(c2h, os.O_RDONLY)
        h2c_fd = os.open(h2c, os.O_WRONLY)
        stdin_fd = sys.stdin.fileno()
        stdout_fd = sys.stdout.fileno()
        t_c2h = threading.Thread(target=_pump_fds, args=(c2h_fd, stdout_fd, True), daemon=True)
        t_h2c = threading.Thread(target=_pump_fds, args=(stdin_fd, h2c_fd, False), daemon=True)
        t_c2h.start()
        t_h2c.start()
        t_h2c.join()
        t_c2h.join(timeout=0.5)
        return 0
    finally:
        for fd in (c2h_fd, h2c_fd):
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
        _cleanup_fifo_dir(fifo_dir)


def _connect_fifo(fifo_dir, timeout_sec=10.0):
    c2h = fifo_dir / "c2h.fifo"
    h2c = fifo_dir / "h2c.fifo"
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if c2h.exists() and h2c.exists():
            break
        time.sleep(0.02)
    else:
        sys.stderr.write("FIFO relay directory not ready after %ss: %s\\n" % (timeout_sec, fifo_dir))
        sys.stderr.flush()
        return 1

    c2h_fd = None
    h2c_fd = None
    c2h_owned_by_thread = False
    try:
        # Match _serve_fifo open order: c2h first, h2c second.
        c2h_fd = os.open(c2h, os.O_WRONLY)
        h2c_fd = os.open(h2c, os.O_RDONLY)
        stdin_fd = sys.stdin.fileno()
        stdout_fd = sys.stdout.fileno()
        # Half-close c2h on client stdin EOF while keeping h2c -> stdout open for replies.
        t_c2h = threading.Thread(target=_pump_fds, args=(stdin_fd, c2h_fd, True), daemon=True)
        t_h2c = threading.Thread(target=_pump_fds, args=(h2c_fd, stdout_fd, False), daemon=True)
        c2h_owned_by_thread = True
        t_c2h.start()
        t_h2c.start()
        t_h2c.join()
        return 0
    finally:
        if c2h_fd is not None and not c2h_owned_by_thread:
            with contextlib.suppress(OSError):
                os.close(c2h_fd)
        if h2c_fd is not None:
            with contextlib.suppress(OSError):
                os.close(h2c_fd)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="fifo-relay", description="POSIX FIFO dual-pipe relay.")
    sub = parser.add_subparsers(dest="mode", required=True)
    serve = sub.add_parser("serve-fifo")
    serve.add_argument("fifo_dir", type=pathlib.Path)
    connect = sub.add_parser("connect-fifo")
    connect.add_argument("fifo_dir", type=pathlib.Path)
    connect.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args(argv)
    if args.mode == "serve-fifo":
        return _serve_fifo(args.fifo_dir)
    return _connect_fifo(args.fifo_dir, timeout_sec=args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
"""


class HostMcpPipeBridge:
    """Serve JSON-RPC MCP requests coming from a sandboxed process over a dedicated StdioStream."""

    def __init__(
        self,
        stream: StdioStream,
        handler: McpJsonRpcHandler,
        *,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self._stream = stream
        self._handler = handler
        self._on_close = on_close
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    def start(self) -> None:
        """Start the background loop forwarding sandbox NDJSON requests to the host handler."""
        if self._task is None:
            self._task = asyncio.create_task(self._serve_loop())

    async def _serve_loop(self) -> None:
        try:
            while not self._closed:
                line = await self._stream.read_line()
                if line is None:
                    return
                try:
                    kind, message = decode_line(line)
                except Exception as exc:
                    await self._stream.write_line(encode_message(make_error("unknown", ERR_INTERNAL, str(exc))))
                    continue
                if kind != "message":
                    continue
                try:
                    response = await self._handler(message)
                except Exception as exc:
                    req_id = message.get("id")
                    if req_id is not None:
                        await self._stream.write_line(encode_message(make_error(req_id, ERR_INTERNAL, str(exc))))
                    continue
                if response is not None:
                    await self._stream.write_line(encode_message(response))
        except OSError:
            return
        finally:
            if not self._closed:
                self._closed = True
                with contextlib.suppress(Exception):
                    await self._stream.close()
                if self._on_close is not None:
                    self._on_close()

    async def close(self) -> None:
        """Stop the forwarding loop and close the dedicated stdio pipe."""
        if self._closed:
            return
        self._closed = True
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        try:
            await self._stream.close()
        finally:
            if self._on_close is not None:
                self._on_close()


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    offset = 0
    while offset < len(view):
        written = os.write(fd, view[offset:])
        if written <= 0:
            raise BrokenPipeError("Short write in FIFO relay")
        offset += written


def _pump_fds(src_fd: int, dst_fd: int, *, close_dst_on_eof: bool = False) -> None:
    try:
        while True:
            chunk = os.read(src_fd, _CHUNK_SIZE)
            if not chunk:
                return
            _write_all(dst_fd, chunk)
    except OSError:
        return
    finally:
        if close_dst_on_eof:
            with contextlib.suppress(OSError):
                os.close(dst_fd)


def _serve_fifo(fifo_dir: Path) -> int:
    c2h = fifo_dir / "c2h.fifo"
    h2c = fifo_dir / "h2c.fifo"
    fifo_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(fifo_dir, 0o700)
    for path in (c2h, h2c):
        if path.exists():
            path.unlink()
        os.mkfifo(path, 0o600)

    def _cleanup() -> None:
        shutil.rmtree(fifo_dir, ignore_errors=True)

    def _on_signal(_signum: int, _frame: Any) -> None:
        _cleanup()
        raise _RelayTerminated()

    signal.signal(signal.SIGTERM, _on_signal)
    c2h_fd: int | None = None
    h2c_fd: int | None = None
    try:
        # Notify host over stderr so stdout remains pure NDJSON for HostMcpPipeBridge.
        _fifo_logger().info("%s", json.dumps({"event": "fifo_ready", "dir": str(fifo_dir)}))
        # Symmetric open order with _connect_fifo prevents FIFO open deadlock.
        c2h_fd = os.open(c2h, os.O_RDONLY, 0o600)
        h2c_fd = os.open(h2c, os.O_WRONLY, 0o600)
        stdin_fd = sys.stdin.fileno()
        stdout_fd = sys.stdout.fileno()

        t_c2h = threading.Thread(
            target=_pump_fds,
            args=(c2h_fd, stdout_fd),
            kwargs={"close_dst_on_eof": True},
            daemon=True,
        )
        t_h2c = threading.Thread(target=_pump_fds, args=(stdin_fd, h2c_fd), daemon=True)
        t_c2h.start()
        t_h2c.start()
        # Wait for client EOF (t_c2h closes stdout_fd so host replies and closes stdin),
        # then wait for t_h2c to flush any final reply bytes into h2c_fd.
        t_h2c.join()
        t_c2h.join(timeout=0.5)
        return 0
    except _RelayTerminated:
        return 0
    finally:
        if c2h_fd is not None:
            with contextlib.suppress(OSError):
                os.close(c2h_fd)
        if h2c_fd is not None:
            with contextlib.suppress(OSError):
                os.close(h2c_fd)
        _cleanup()


def _connect_fifo(fifo_dir: Path, *, timeout_sec: float = 10.0) -> int:
    c2h = fifo_dir / "c2h.fifo"
    h2c = fifo_dir / "h2c.fifo"
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if c2h.exists() and h2c.exists():
            break
        time.sleep(0.02)
    else:
        _fifo_logger().error("FIFO relay directory not ready after %ss: %s", timeout_sec, fifo_dir)
        return 1

    c2h_fd: int | None = None
    h2c_fd: int | None = None
    c2h_owned_by_thread = False
    try:
        # Match _serve_fifo open order: c2h first, h2c second.
        c2h_fd = os.open(c2h, os.O_WRONLY, 0o600)
        h2c_fd = os.open(h2c, os.O_RDONLY, 0o600)
        stdin_fd = sys.stdin.fileno()
        stdout_fd = sys.stdout.fileno()

        # On client stdin EOF, close c2h_fd (half-close) while keeping h2c->stdout alive for replies.
        t_c2h = threading.Thread(
            target=_pump_fds,
            args=(stdin_fd, c2h_fd),
            kwargs={"close_dst_on_eof": True},
            daemon=True,
        )
        t_h2c = threading.Thread(target=_pump_fds, args=(h2c_fd, stdout_fd), daemon=True)
        c2h_owned_by_thread = True
        t_c2h.start()
        t_h2c.start()
        t_h2c.join()
        return 0
    finally:
        if c2h_fd is not None and not c2h_owned_by_thread:
            with contextlib.suppress(OSError):
                os.close(c2h_fd)
        if h2c_fd is not None:
            with contextlib.suppress(OSError):
                os.close(h2c_fd)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for pure-POSIX FIFO dual-pipe MCP relay (zero .sock / AF_UNIX)."""
    parser = argparse.ArgumentParser(prog="corsi-mcp-relay", description="POSIX FIFO dual-pipe MCP relay.")
    sub = parser.add_subparsers(dest="mode", required=True)
    serve = sub.add_parser("serve-fifo", help="Host-attached sandbox server creating bidirectional FIFOs.")
    serve.add_argument("fifo_dir", type=Path)
    connect = sub.add_parser("connect-fifo", help="Agent-launched sandbox client attaching to existing FIFOs.")
    connect.add_argument("fifo_dir", type=Path)
    connect.add_argument("--timeout", type=float, default=10.0)
    args = parser.parse_args(argv)
    if args.mode == "serve-fifo":
        return _serve_fifo(args.fifo_dir)
    return _connect_fifo(args.fifo_dir, timeout_sec=args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
