# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""JiuwenSwarm local daemon and remote gateway runtime providers."""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml

from corsi.contracts.acp import McpServerSpec
from corsi.harness.runtime.protocol import RuntimeHandle
from corsi.harness.transport.specs import build_acp_spawn_spec

_DEFAULT_HOST = "127.0.0.1"
_POLL_INTERVAL_SEC = 0.05
_STDERR_TAIL_BYTES = 4096


def _allocate_distinct_ports(count: int = 3, host: str = _DEFAULT_HOST) -> tuple[int, ...]:
    """Reserve and release ``count`` distinct ephemeral TCP ports on ``host``."""
    sockets: list[socket.socket] = []
    try:
        ports: list[int] = []
        for _ in range(count):
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind((host, 0))
            sock.listen(1)
            sockets.append(sock)
            ports.append(int(sock.getsockname()[1]))
        return tuple(ports)
    finally:
        for sock in sockets:
            sock.close()


def _resolve_executable(explicit: str | Path | None, default_name: str, *, required: bool) -> Path | None:
    """Resolve an executable path, failing closed when explicitly supplied or required."""
    if explicit is not None:
        resolved = Path(explicit).resolve()
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            raise FileNotFoundError(f"Executable missing or not executable for {default_name!r}: {resolved}")
        return resolved
    found = shutil.which(default_name)
    if found is not None:
        return Path(found).resolve()
    if required:
        raise FileNotFoundError(f"Required executable not found on PATH: {default_name!r}")
    return None


def _format_dotenv_value(value: str) -> str:
    """Format a dotenv value safely when it contains whitespace or special characters."""
    if value == "":
        return ""
    needs_quote = any(ch in value for ch in (" ", "\t", "\n", "\r", "#", '"', "'"))
    if not needs_quote:
        return value
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    return f'"{escaped}"'


def _write_dotenv_file(path: Path, values: Mapping[str, str]) -> None:
    """Write a dotenv file atomically with strict 0o600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    content = "".join(f"{key}={_format_dotenv_value(val)}\n" for key, val in values.items())
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    try:
        with os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8") as handle:
            handle.write(content)
    finally:
        os.chmod(path, 0o600)


def _enforce_isolated_config(
    config_path: Path, *, work_mode: str | None, mcp_server: McpServerSpec | None = None
) -> None:
    """Disable cross-session memory plugin in config.yaml and apply optional work_mode."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    raw: Any = {}
    if config_path.is_file():
        loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw = loaded

    memory = raw.get("memory")
    if not isinstance(memory, dict):
        memory = {}
    plugin = memory.get("plugin")
    if not isinstance(plugin, dict):
        plugin = {}
    # Prevent cross-session contamination via daily_memory/ when sessions share a daemon.
    plugin["default_enabled"] = False
    memory["plugin"] = plugin
    raw["memory"] = memory

    if work_mode is not None:
        raw["work_mode"] = work_mode

    if mcp_server is not None:
        if mcp_server.transport != "stdio" or not mcp_server.command:
            raise ValueError("JiuwenSwarm requires a stdio MCP command")
        entry = mcp_server.to_acp_dict()
        entry.update(enabled=True, transport="stdio", env=dict(mcp_server.env))
        raw["mcp"] = {"servers": [entry]}
        raw["progressive_tool_enabled"] = False
        raw["progressive_tool_optimize"] = False

    config_path.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")


def _read_log_tail(path: Path, *, limit: int = _STDERR_TAIL_BYTES) -> str:
    """Read the last ``limit`` bytes of a process log file for diagnostics."""
    if not path.is_file():
        return ""
    data = path.read_bytes()
    if len(data) > limit:
        data = data[-limit:]
    return data.decode("utf-8", errors="replace").strip()


def _dedupe_path_entries(entries: Sequence[str]) -> str:
    """Join non-empty PATH entries preserving first-seen order."""
    seen: set[str] = set()
    ordered: list[str] = []
    for entry in entries:
        if entry and entry not in seen:
            seen.add(entry)
            ordered.append(entry)
    return ":".join(ordered)


def _validate_gateway_url(gateway_url: str) -> str:
    """Validate that a remote gateway URL uses ws:// or wss:// with a host."""
    cleaned = gateway_url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("ws", "wss") or not parsed.hostname:
        raise ValueError(f"Invalid gateway_url {gateway_url!r}: expected ws:// or wss:// URL with host")
    return cleaned


def _terminate_process_group(
    proc: subprocess.Popen[bytes] | None,
    pid: int | None,
    *,
    timeout_sec: float,
) -> None:
    """Gracefully stop a POSIX process group with SIGTERM, escalating to SIGKILL."""
    target_pid = proc.pid if proc is not None else pid
    if target_pid is None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(target_pid, signal.SIGTERM)

    deadline = time.monotonic() + max(timeout_sec, 0.1)
    while time.monotonic() < deadline:
        if proc is not None:
            if proc.poll() is not None:
                return
        else:
            try:
                os.killpg(target_pid, 0)
            except ProcessLookupError:
                return
        time.sleep(_POLL_INTERVAL_SEC)

    with contextlib.suppress(ProcessLookupError):
        os.killpg(target_pid, signal.SIGKILL)
    if proc is not None:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=1.0)


async def _wait_for_tcp_ready(
    host: str,
    port: int,
    proc: subprocess.Popen[bytes],
    *,
    timeout_sec: float,
    stderr_log: Path,
    stdout_log: Path,
) -> None:
    """Poll ``host:port`` until it accepts TCP connections or the process exits."""
    deadline = time.monotonic() + timeout_sec
    last_error: OSError | None = None
    while True:
        exit_code = proc.poll()
        if exit_code is not None:
            stderr_tail = _read_log_tail(stderr_log)
            stdout_tail = _read_log_tail(stdout_log)
            detail = stderr_tail or stdout_tail or "(no output captured)"
            raise RuntimeError(f"jiuwenswarm-app exited early with code {exit_code}: {detail}")

        try:
            _reader, writer = await asyncio.open_connection(host, port)
        except OSError as exc:
            last_error = exc
            if time.monotonic() >= deadline:
                stderr_tail = _read_log_tail(stderr_log)
                parts = []
                if stderr_tail:
                    parts.append(f"stderr: {stderr_tail}")
                if last_error is not None:
                    parts.append(f"last_error: {last_error}")
                suffix = f" ({'; '.join(parts)})" if parts else ""
                raise TimeoutError(
                    f"Timed out after {timeout_sec:.1f}s waiting for jiuwenswarm-app on {host}:{port}{suffix}"
                ) from None
            await asyncio.sleep(_POLL_INTERVAL_SEC)
        else:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            return


def resolve_managed_bin_dir(
    *,
    python_executable: str | Path | None = None,
    environment: str | Path | None = None,
) -> Path | None:
    """Resolve the managed venv bin directory without dereferencing POSIX venv symlinks."""
    if python_executable:
        return Path(python_executable).parent
    if environment:
        env_root = Path(environment)
        nested_bin = env_root / "venv" / "bin"
        return nested_bin if nested_bin.is_dir() else env_root / "bin"
    return None


class JiuwenSwarmRuntimeProvider:
    """Manage an isolated local jiuwenswarm-app daemon and bind jiuwenswarm-acp to it."""

    def __init__(
        self,
        *,
        backend: str = "jiuwenswarm",
        home_dir: Path | None = None,
        app_bin: str | Path | None = None,
        init_bin: str | Path | None = None,
        acp_bin: str | Path | None = None,
        adapter_command: Sequence[str] = (),
        model_env: Mapping[str, str] | None = None,
        work_mode: str | None = None,
        force_init: bool = True,
        mcp_server: McpServerSpec | None = None,
        ready_timeout_sec: float = 30.0,
        stop_timeout_sec: float = 5.0,
    ) -> None:
        self.backend = backend
        self._home_dir = Path(home_dir) if home_dir is not None else None
        self._app_bin = app_bin
        self._init_bin = init_bin
        self._acp_bin = acp_bin
        self._adapter_command = tuple(adapter_command)
        self._model_env = dict(model_env) if model_env else {}
        self._work_mode = work_mode
        self._force_init = force_init
        self._mcp_server = mcp_server
        self._ready_timeout_sec = ready_timeout_sec
        self._stop_timeout_sec = stop_timeout_sec

    async def start(
        self,
        *,
        working_dir: Path | None = None,
        bin_dir: Path | None = None,
        home_dir: Path | None = None,
        model_env: Mapping[str, str] | None = None,
        candidate_dir: Path | None = None,
        candidate_binary: Path | None = None,
        adapter_command: Sequence[str] = (),
    ) -> RuntimeHandle:
        """Initialize an isolated home, launch jiuwenswarm-app, and wait for gateway readiness."""
        if bin_dir is None and self.backend == "jiuwenswarm" and not (self._app_bin or self._acp_bin or self._init_bin):
            from corsi.harness.jiuwenswarm.environment import selected_bin_dir

            bin_dir = selected_bin_dir()
        if bin_dir is None:
            resolved_app = _resolve_executable(self._app_bin, "jiuwenswarm-app", required=True)
            resolved_init = _resolve_executable(self._init_bin, "jiuwenswarm-init", required=False)
            resolved_acp = _resolve_executable(self._acp_bin, "jiuwenswarm-acp", required=False)
        else:
            # Never mix an explicitly selected environment with another installation on PATH.
            resolved_app = _resolve_executable(bin_dir / "jiuwenswarm-app", "jiuwenswarm-app", required=True)
            resolved_acp = _resolve_executable(bin_dir / "jiuwenswarm-acp", "jiuwenswarm-acp", required=True)
            resolved_init = bin_dir / "jiuwenswarm-init"
            if not resolved_init.is_file() or not os.access(resolved_init, os.X_OK):
                resolved_init = None

        supplied_home = home_dir if home_dir is not None else self._home_dir
        owns_home_dir = supplied_home is None
        if self._mcp_server and not owns_home_dir:
            raise ValueError("MCP injection requires a temporary JiuwenSwarm home")
        if supplied_home is None:
            resolved_home = Path(tempfile.mkdtemp(prefix="corsi-jiuwenswarm-home-")).resolve()
        else:
            resolved_home = Path(supplied_home).resolve()
            resolved_home.mkdir(parents=True, exist_ok=True)

        proc: subprocess.Popen[bytes] | None = None
        dotenv_paths: list[Path] = []
        try:
            merged_env = dict(self._model_env)
            if model_env:
                merged_env.update({str(k): str(v) for k, v in model_env.items()})
            # Keep CO-RSI's host/venv site-packages out of the isolated JiuwenSwarm runtime.
            merged_env.pop("PYTHONPATH", None)

            if bin_dir is not None:
                merged_env.pop("PYTHONHOME", None)
                merged_env["VIRTUAL_ENV"] = str(bin_dir.parent)
                base_path = merged_env.get("PATH") or os.environ.get("PATH") or "/usr/bin:/bin"
                merged_env["PATH"] = _dedupe_path_entries([str(bin_dir), *base_path.split(os.pathsep)])

            workspace = resolved_home
            if resolved_init is not None:
                await self._run_init(resolved_init, resolved_home, merged_env)
                # Some releases initialize HOME/.jiuwenswarm regardless of JIUWENSWARM_DATA_DIR.
                nested = resolved_home / ".jiuwenswarm"
                if not self._force_init and (nested / "config" / "config.yaml").is_file():
                    workspace = nested
            else:
                (resolved_home / "config").mkdir(parents=True, exist_ok=True)
                (resolved_home / "infra" / "config").mkdir(parents=True, exist_ok=True)

            if candidate_dir is not None:
                candidate_path = Path(candidate_dir).resolve()
                if candidate_path.is_dir():
                    shutil.copytree(candidate_path, workspace, dirs_exist_ok=True)

            config_path = workspace / "config" / "config.yaml"
            _enforce_isolated_config(config_path, work_mode=self._work_mode, mcp_server=self._mcp_server)

            base_path = merged_env.get("PATH") or os.environ.get("PATH") or "/usr/bin:/bin"
            path_entries = [str(resolved_app.parent)]
            if resolved_acp is not None:
                path_entries.append(str(resolved_acp.parent))
            path_entries.extend(base_path.split(":"))
            combined_path = _dedupe_path_entries(path_entries)

            app_env = dict(merged_env)
            app_env["HOME"] = str(resolved_home)
            app_env["PATH"] = combined_path

            stdout_log = resolved_home / "jiuwenswarm-app.stdout.log"
            stderr_log = resolved_home / "jiuwenswarm-app.stderr.log"
            isolated_env_path = resolved_home / "isolated.env"
            max_bind_attempts = 3
            last_start_error: RuntimeError | None = None
            for attempt in range(max_bind_attempts):
                agent_port, gateway_port, web_port = _allocate_distinct_ports(3, _DEFAULT_HOST)
                dotenv_values = self._build_dotenv_values(
                    resolved_home,
                    merged_env,
                    workspace=workspace,
                    agent_port=agent_port,
                    gateway_port=gateway_port,
                    web_port=web_port,
                )
                dotenv_paths = [
                    isolated_env_path,
                    workspace / "config" / ".env",
                    workspace / "infra" / "config" / ".env",
                ]
                _write_dotenv_file(dotenv_paths[0], dotenv_values)
                _write_dotenv_file(dotenv_paths[1], dotenv_values)
                _write_dotenv_file(dotenv_paths[2], dotenv_values)
                attempt_env = dict(app_env)
                attempt_env.update(dotenv_values)

                with stdout_log.open("wb") as out_fh, stderr_log.open("wb") as err_fh:
                    proc = subprocess.Popen(
                        [str(resolved_app), "--dotenv", str(isolated_env_path)],
                        env=attempt_env,
                        cwd=str(resolved_home),
                        stdin=subprocess.DEVNULL,
                        stdout=out_fh,
                        stderr=err_fh,
                        start_new_session=True,
                    )
                try:
                    await _wait_for_tcp_ready(
                        _DEFAULT_HOST,
                        gateway_port,
                        proc,
                        timeout_sec=self._ready_timeout_sec,
                        stderr_log=stderr_log,
                        stdout_log=stdout_log,
                    )
                    break
                except RuntimeError as exc:
                    last_start_error = exc
                    lowered = str(exc).lower()
                    is_port_race = (
                        "address already in use" in lowered
                        or "eaddrinuse" in lowered
                        or "errno 48" in lowered
                        or "errno 98" in lowered
                    )
                    await asyncio.to_thread(
                        _terminate_process_group, proc, proc.pid, timeout_sec=self._stop_timeout_sec
                    )
                    proc = None
                    if not is_port_race or attempt + 1 >= max_bind_attempts:
                        raise
            else:
                if last_start_error is None:
                    raise RuntimeError("jiuwenswarm-app failed to start after port allocation retries")
                raise last_start_error

            gateway_url = f"ws://{_DEFAULT_HOST}:{gateway_port}/acp"
            acp_home = resolved_home / "acp_home"
            acp_env = dict(merged_env)
            acp_env["PATH"] = combined_path

            if adapter_command:
                effective_cmd: Sequence[str] = tuple(adapter_command)
            elif self._adapter_command:
                effective_cmd = self._adapter_command
            elif (bin_dir is not None or self._acp_bin is not None) and resolved_acp is not None:
                effective_cmd = (str(resolved_acp), "--gateway-url", gateway_url)
            else:
                effective_cmd = ()

            spawn_spec = build_acp_spawn_spec(
                self.backend,
                home_dir=acp_home,
                model_env=acp_env,
                candidate_binary=candidate_binary,
                adapter_command=effective_cmd,
                gateway_url=gateway_url,
            )
            resolved_working = Path(working_dir).resolve() if working_dir is not None else resolved_home
            resolved_working.mkdir(parents=True, exist_ok=True)
        except BaseException:
            if proc is not None:
                await asyncio.to_thread(_terminate_process_group, proc, proc.pid, timeout_sec=self._stop_timeout_sec)
            for path in dotenv_paths:
                path.unlink(missing_ok=True)
            if owns_home_dir:
                shutil.rmtree(resolved_home, ignore_errors=True)
            raise

        return RuntimeHandle(
            backend=self.backend,
            spawn_spec=spawn_spec,
            working_dir=resolved_working,
            gateway_url=gateway_url,
            home_dir=resolved_home,
            metadata={
                "owns_home_dir": owns_home_dir,
                "provider": "jiuwenswarm",
                "pid": proc.pid,
                "process": proc,
                "agent_port": agent_port,
                "gateway_port": gateway_port,
                "web_port": web_port,
                "dotenv_path": str(isolated_env_path),
                "dotenv_paths": [str(path) for path in dotenv_paths],
                "config_path": str(config_path),
                "stderr_log": str(stderr_log),
            },
        )

    async def stop(self, handle: RuntimeHandle) -> None:
        """Stop the jiuwenswarm-app process group and clean owned temp state idempotently."""
        proc_obj = handle.metadata.get("process")
        proc = proc_obj if isinstance(proc_obj, subprocess.Popen) else None
        pid_obj = handle.metadata.get("pid")
        pid = pid_obj if isinstance(pid_obj, int) else None
        if proc is not None or pid is not None:
            await asyncio.to_thread(_terminate_process_group, proc, pid, timeout_sec=self._stop_timeout_sec)
        cleanup_paths = list(handle.metadata.get("dotenv_paths") or ())
        single_dotenv = handle.metadata.get("dotenv_path")
        if single_dotenv and single_dotenv not in cleanup_paths:
            cleanup_paths.append(single_dotenv)
        for raw_path in cleanup_paths:
            Path(raw_path).unlink(missing_ok=True)
        if handle.metadata.get("owns_home_dir") and handle.home_dir is not None:
            shutil.rmtree(handle.home_dir, ignore_errors=True)

    async def _run_init(self, init_bin: Path, home_dir: Path, merged_env: Mapping[str, str]) -> None:
        """Keep forced initialization by default. Fresh homes can avoid the shared port check."""
        init_env = dict(merged_env)
        init_env["HOME"] = str(home_dir)
        init_env["JIUWENSWARM_DATA_DIR"] = str(home_dir)
        init_env["JIUWENSWARM_HOME"] = str(home_dir)
        init_env.setdefault("PATH", os.environ.get("PATH") or "/usr/bin:/bin")
        command = [str(init_bin)]
        if self._force_init:
            command.append("-f")
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=init_env,
            cwd=str(home_dir),
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(input=b"en\n"),
                timeout=self._ready_timeout_sec,
            )
        except TimeoutError:
            process.kill()
            await process.wait()
            raise TimeoutError(f"Timed out running {' '.join(command)} in {home_dir}") from None
        except BaseException:
            if process.returncode is None:
                process.kill()
                with contextlib.suppress(OSError):
                    await process.wait()
            raise
        if process.returncode != 0:
            detail = (stderr or stdout).decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"jiuwenswarm-init exited with code {process.returncode}: {detail}")

    @staticmethod
    def _build_dotenv_values(
        home_dir: Path,
        merged_env: Mapping[str, str],
        *,
        workspace: Path,
        agent_port: int,
        gateway_port: int,
        web_port: int,
    ) -> dict[str, str]:
        """Build isolated environment variables for jiuwenswarm-app dotenv files."""
        api_base = merged_env.get("API_BASE") or merged_env.get("OPENAI_BASE_URL") or ""
        api_key = merged_env.get("API_KEY") or merged_env.get("OPENAI_API_KEY") or ""
        model_name = merged_env.get("MODEL_NAME") or merged_env.get("OPENAI_MODEL") or ""
        model_provider = merged_env.get("MODEL_PROVIDER") or "OpenAI"
        return {
            "JIUWENSWARM_DATA_DIR": str(workspace),
            "JIUWENSWARM_HOME": str(home_dir),
            "API_BASE": api_base,
            "API_KEY": api_key,
            "MODEL_NAME": model_name,
            "MODEL_PROVIDER": model_provider,
            "ENDPOINT_PROFILE": "openai",
            "OPENAI_API_KEY": api_key,
            "OPENAI_BASE_URL": api_base,
            "AGENT_HOST": _DEFAULT_HOST,
            "AGENT_PORT": str(agent_port),
            "AGENT_SERVER_HOST": _DEFAULT_HOST,
            "AGENT_SERVER_PORT": str(agent_port),
            "GATEWAY_HOST": _DEFAULT_HOST,
            "GATEWAY_PORT": str(gateway_port),
            "WEB_HOST": _DEFAULT_HOST,
            "WEB_PORT": str(web_port),
        }


class RemoteGatewayRuntimeProvider:
    """Attach an ACP client to an already-running remote ws:// or wss:// gateway."""

    def __init__(
        self,
        gateway_url: str,
        *,
        backend: str = "jiuwenswarm",
        home_dir: Path | None = None,
        adapter_command: Sequence[str] = (),
        model_env: Mapping[str, str] | None = None,
    ) -> None:
        self.gateway_url = _validate_gateway_url(gateway_url)
        self.backend = backend
        self._home_dir = Path(home_dir) if home_dir is not None else None
        self._adapter_command = tuple(adapter_command)
        self._model_env = dict(model_env) if model_env else {}

    async def start(
        self,
        *,
        working_dir: Path | None = None,
        home_dir: Path | None = None,
        model_env: Mapping[str, str] | None = None,
        candidate_dir: Path | None = None,
        candidate_binary: Path | None = None,
        adapter_command: Sequence[str] = (),
    ) -> RuntimeHandle:
        """Build an ACP SpawnSpec targeting the pre-existing remote gateway URL."""
        supplied_home = home_dir if home_dir is not None else self._home_dir
        owns_home_dir = supplied_home is None
        if supplied_home is None:
            resolved_home = Path(tempfile.mkdtemp(prefix=f"corsi-{self.backend}-remote-")).resolve()
        else:
            resolved_home = Path(supplied_home).resolve()

        try:
            merged_env = dict(self._model_env)
            if model_env:
                merged_env.update({str(k): str(v) for k, v in model_env.items()})
            if candidate_dir is not None:
                merged_env.setdefault("CORSI_CANDIDATE_DIR", str(Path(candidate_dir).resolve()))

            effective_cmd = tuple(adapter_command) if adapter_command else self._adapter_command
            spawn_spec = build_acp_spawn_spec(
                self.backend,
                home_dir=resolved_home,
                model_env=merged_env or None,
                candidate_binary=candidate_binary,
                adapter_command=effective_cmd,
                gateway_url=self.gateway_url,
            )
            resolved_working = Path(working_dir).resolve() if working_dir is not None else resolved_home
            resolved_working.mkdir(parents=True, exist_ok=True)
        except BaseException:
            if owns_home_dir:
                shutil.rmtree(resolved_home, ignore_errors=True)
            raise

        return RuntimeHandle(
            backend=self.backend,
            spawn_spec=spawn_spec,
            working_dir=resolved_working,
            gateway_url=self.gateway_url,
            home_dir=resolved_home,
            metadata={"owns_home_dir": owns_home_dir, "provider": "remote_gateway"},
        )

    @staticmethod
    async def stop(handle: RuntimeHandle) -> None:
        """No-op for the remote gateway; remove only provider-owned temp HOME if created."""
        if handle.metadata.get("owns_home_dir") and handle.home_dir is not None:
            shutil.rmtree(handle.home_dir, ignore_errors=True)
