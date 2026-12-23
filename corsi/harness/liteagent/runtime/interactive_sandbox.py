# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Isolated LiteAgent subprocess with two explicitly assigned loopback channels."""

import asyncio
import os
import sys
import sysconfig
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

BWRAP = Path("/usr/bin/bwrap")


def require_available():
    if sys.platform != "linux" or not os.access(BWRAP, os.X_OK):
        raise ValueError("Isolated LiteAgent requires Bubblewrap on Linux")


async def _copy(reader, writer):
    chunk = await reader.read(65536)
    while chunk:
        writer.write(chunk)
        await writer.drain()
        chunk = await reader.read(65536)
    if writer.can_write_eof():
        writer.write_eof()


@asynccontextmanager
async def _listener(start, destination):
    connections = set()

    async def relay(reader, writer):
        here = asyncio.current_task()
        connections.add(here)
        upstream = None
        copies = []
        try:
            other, upstream = await destination()
            copies = [
                asyncio.create_task(_copy(reader, upstream)),
                asyncio.create_task(_copy(other, writer)),
            ]
            await asyncio.gather(*copies)
        except OSError:
            # The application sees a closed channel and classifies its own request.
            pass
        finally:
            for task in copies:
                task.cancel()
            if upstream is not None:
                upstream.close()
            writer.close()
            await asyncio.gather(*copies, return_exceptions=True)
            connections.discard(here)

    server = await start(relay)
    try:
        yield server
    finally:
        server.close()
        pending = tuple(connections)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await server.wait_closed()


def _loopback(url):
    address = urlsplit(url)
    if (
        address.netloc != f"127.0.0.1:{address.port}"
        or address.scheme != "http"
        or any((address.query, address.fragment, not address.port))
    ):
        raise ValueError("Sandbox channels require an assigned local HTTP endpoint")
    return address


def _mounts(source, entry):
    # Mount the interpreter and its packages without mounting the surrounding user workspace.
    paths = {Path("/usr/lib"), Path("/lib"), Path("/lib64"), Path(sys.executable)}
    base = Path(sys.base_prefix)
    if base not in (Path("/usr"), Path("/usr/local")):
        paths.add(base)
    paths.update(Path(sysconfig.get_path(key)) for key in ("purelib", "platlib", "stdlib"))
    paths.add(entry.parents[3])
    venv_config = Path(sys.prefix) / "pyvenv.cfg"
    if venv_config.is_file():
        paths.add(venv_config)
        for line in venv_config.read_text(encoding="utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "home":
                prefix = Path(value.strip()).parent
                if prefix not in (Path("/usr"), Path("/usr/local")) and prefix.resolve() == base.resolve():
                    paths.add(prefix)
    mounts = []
    for path in sorted(paths):
        if path.exists():
            mounts.extend(("--ro-bind", str(path), str(path)))
    return [*mounts, "--ro-bind", str(source), "/candidate"]


@asynccontextmanager
async def sandbox_command(source, entry, request):
    """Mount only candidate inputs, trusted runtime dependencies and assigned sockets."""
    require_available()
    simulator = request.get("runtime_tools")
    if not isinstance(simulator, dict):
        raise ValueError("Isolated LiteAgent requires an interactive task environment")
    endpoints = {
        "model": _loopback(request["llm_config"]["base_url"]),
        "simulator": _loopback(simulator["url"]),
    }
    command = [
        str(BWRAP),
        "--unshare-user",
        "--unshare-pid",
        "--unshare-net",
        "--unshare-ipc",
        "--unshare-uts",
        "--die-with-parent",
        "--new-session",
        "--cap-drop",
        "ALL",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "--tmpfs",
        "/tmp",
        "--tmpfs",
        "/task",
        "--clearenv",
        "--setenv",
        "HOME",
        "/tmp",
        "--chdir",
        "/task",
        *_mounts(source, entry),
    ]
    with TemporaryDirectory(prefix="corsi-bridge-") as directory:
        async with AsyncExitStack() as stack:
            channels = {}
            for name, endpoint in endpoints.items():
                socket = str(Path(directory) / f"{name}.sock")
                await stack.enter_async_context(
                    _listener(
                        lambda relay, path=socket: asyncio.start_unix_server(relay, path),
                        lambda port=endpoint.port: asyncio.open_connection("127.0.0.1", port),
                    )
                )
                inside = f"/{name}.sock"
                command.extend(("--ro-bind", socket, inside))
                channels[name] = dict(socket=inside, path=endpoint.path)
            yield (
                [
                    *command,
                    "--",
                    sys.executable,
                    "-I",
                    "-B",
                    str(entry),
                ],
                dict(request, workspace_dir="/candidate", working_dir="/task", sandbox_channels=channels),
            )


@asynccontextmanager
async def sandbox_endpoints(request):
    """Start the two loopback listeners inside the isolated network namespace."""
    channels = request.pop("sandbox_channels", None)
    if channels is None:
        yield
        return
    async with AsyncExitStack() as stack:
        addresses = {}
        for name, channel in channels.items():
            server = await stack.enter_async_context(
                _listener(
                    lambda relay: asyncio.start_server(relay, "127.0.0.1", 0),
                    lambda path=channel["socket"]: asyncio.open_unix_connection(path),
                )
            )
            port = server.sockets[0].getsockname()[1]
            addresses[name] = f"http://127.0.0.1:{port}{channel['path']}"
        request["llm_config"]["base_url"] = addresses["model"]
        request["runtime_tools"]["url"] = addresses["simulator"]
        yield
