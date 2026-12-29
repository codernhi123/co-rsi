# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""macOS OS-light sandbox backend built on Seatbelt (/usr/bin/sandbox-exec)."""

from __future__ import annotations

import asyncio
import os
import signal
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from corsi.contracts.acp import StdioStream

from .posix_light import PosixLightSandboxBase
from .protocol import (
    BackendCapabilities,
    ExecResult,
    IsolationLevel,
    NetworkMode,
    SandboxSpec,
    SandboxUnavailableError,
)

_DEFAULT_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_SYSTEM_READ_PATHS: tuple[str, ...] = (
    "/usr",
    "/bin",
    "/sbin",
    "/System",
    "/Library",
    "/private/etc",
    "/private/var/db",
)


def sbpl_escape(value: str) -> str:
    """Escape a path string for safe inclusion in a Seatbelt SBPL profile."""
    if any(ch in value for ch in ("\x00", "\n", "\r")):
        raise ValueError(f"Unsafe control character in SBPL path: {value!r}")
    return value.replace("\\", "\\\\").replace('"', '\\"')


_sbpl_escape = sbpl_escape


def _python_read_prefixes() -> list[str]:
    candidates = (
        sys.prefix,
        sys.base_prefix,
        str(Path(sys.executable).resolve().parent.parent),
    )
    resolved: list[str] = []
    for raw in candidates:
        if not raw:
            continue
        real = os.path.realpath(raw)
        if real not in resolved:
            resolved.append(real)
    return resolved


def build_sbpl_profile(
    workspace_dir: str | Path,
    *,
    network_mode: NetworkMode,
    denied_paths: Sequence[str] = (),
    proxy_port: int | None = None,
    extra_read_paths: Sequence[str] = (),
) -> str:
    """Build a fail-closed Seatbelt SBPL profile using realpath-canonicalized paths."""
    if network_mode not in ("no-network", "egress-gateway"):
        raise ValueError(f"Unsupported network_mode: {network_mode!r}")

    real_workspace = os.path.realpath(str(workspace_dir))

    read_subpaths: list[str] = list(_SYSTEM_READ_PATHS)
    for prefix in _python_read_prefixes():
        if prefix not in read_subpaths:
            read_subpaths.append(prefix)
    for extra in extra_read_paths:
        real_extra = os.path.realpath(str(extra))
        if real_extra not in read_subpaths:
            read_subpaths.append(real_extra)

    real_denied: list[str] = []
    for raw_denied in denied_paths:
        denied_str = str(raw_denied).strip()
        if not denied_str:
            continue
        # Anchor relative denied paths inside the sandbox workspace, never host CWD.
        candidate = denied_str if os.path.isabs(denied_str) else os.path.join(real_workspace, denied_str)
        resolved_denied = os.path.realpath(candidate)
        if resolved_denied not in real_denied:
            real_denied.append(resolved_denied)

    lines: list[str] = [
        "(version 1)",
        "(deny default)",
        "(allow process-exec)",
        "(allow process-fork)",
        "(allow sysctl-read)",
        "(allow mach-lookup)",
        "(allow signal (target self))",
        "(allow file-read-metadata)",
        '(allow file-read* (literal "/"))',
        '(allow file-read* file-write* (literal "/dev/null") (literal "/dev/tty"))',
        '(allow file-read* (literal "/dev/urandom") (literal "/dev/random") (literal "/dev/zero"))',
    ]

    subpath_clauses = " ".join(f'(subpath "{_sbpl_escape(path)}")' for path in read_subpaths)
    lines.append(f"(allow file-read* {subpath_clauses})")

    lines.append(f'(allow file-read* file-write* (subpath "{_sbpl_escape(real_workspace)}"))')
    for denied in real_denied:
        lines.append(f'(deny file-write* (subpath "{_sbpl_escape(denied)}"))')

    if network_mode == "no-network":
        lines.append("(deny network*)")
    else:
        if type(proxy_port) is not int or not 1 <= proxy_port <= 65535:
            raise ValueError(f"proxy_port must be an int in 1..65535 for egress-gateway, got {proxy_port!r}")
        lines.append("(deny network*)")
        lines.append(f'(allow network-outbound (remote ip "localhost:{proxy_port}"))')
        lines.append(f'(allow network-outbound (remote ip "127.0.0.1:{proxy_port}"))')

    return "\n".join(lines) + "\n"


def _validate_seatbelt_stderr(stderr_text: str) -> None:
    if "sandbox_apply" in stderr_text and "Operation not permitted" in stderr_text:
        raise SandboxUnavailableError(
            "Seatbelt sandbox-exec unavailable inside outer sandbox (Operation not permitted)"
        )


class SeatbeltDarwinBackend(PosixLightSandboxBase):
    """SandboxBackend using macOS /usr/bin/sandbox-exec (Seatbelt)."""

    _backend_type = "seatbelt_darwin"
    _workspace_prefix = "corsi-seatbelt-"
    _realpath_workspace = True
    _default_path = "/usr/bin:/bin:/usr/sbin:/sbin"

    def __init__(
        self,
        *,
        sandbox_exec_bin: str = _DEFAULT_SANDBOX_EXEC,
        platform: str | None = None,
        verify_exec_probe: Callable[..., Any] | None = None,
        workspace_root: Path | None = None,
        event_log: Any = None,
    ) -> None:
        super().__init__(
            platform=platform,
            verify_exec_probe=verify_exec_probe,
            workspace_root=workspace_root,
            event_log=event_log,
        )
        self._sandbox_exec_bin = sandbox_exec_bin

    async def _run_probe_cmd(self, profile_path: Path, cwd: str, argv: Sequence[str]) -> tuple[int, str, str]:
        proc = await asyncio.create_subprocess_exec(
            self._sandbox_exec_bin,
            "-f",
            str(profile_path),
            *argv,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        except TimeoutError as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
            raise SandboxUnavailableError("Seatbelt preflight probe timed out") from exc
        return (
            int(proc.returncode or 0),
            stdout_b.decode("utf-8", errors="replace"),
            stderr_b.decode("utf-8", errors="replace"),
        )

    async def preflight(self, required_level: IsolationLevel) -> None:
        if required_level != "os_light":
            raise SandboxUnavailableError(f"SeatbeltDarwinBackend only supports 'os_light', got {required_level!r}")
        target_platform = self._current_platform()
        if target_platform != "darwin":
            raise SandboxUnavailableError(f"SeatbeltDarwinBackend requires darwin, got {target_platform!r}")
        if not Path(self._sandbox_exec_bin).is_file():
            raise SandboxUnavailableError(f"sandbox-exec not found at {self._sandbox_exec_bin!r}")

        if await self._run_custom_verify_probe("Seatbelt"):
            return

        with (
            tempfile.TemporaryDirectory(prefix="corsi-sb-ws-") as ws_dir,
            tempfile.TemporaryDirectory(prefix="corsi-sb-out-") as outside_dir,
        ):
            real_ws = os.path.realpath(ws_dir)
            real_outside = os.path.realpath(outside_dir)
            profile_text = build_sbpl_profile(real_ws, network_mode="no-network")
            profile_path = Path(real_ws) / ".preflight.sb"
            profile_path.write_text(profile_text, encoding="utf-8")

            rc_echo, out_echo, err_echo = await self._run_probe_cmd(profile_path, real_ws, ["/bin/echo", "ok"])
            _validate_seatbelt_stderr(err_echo)
            if rc_echo != 0 or "ok" not in out_echo:
                raise SandboxUnavailableError(f"Seatbelt echo probe failed (rc={rc_echo}): {err_echo.strip()}")

            escape_target = Path(real_outside) / "escape.txt"
            rc_write, _, _ = await self._run_probe_cmd(
                profile_path,
                real_ws,
                ["/usr/bin/touch", str(escape_target)],
            )
            if rc_write == 0 or escape_target.exists():
                raise SandboxUnavailableError("Seatbelt probe failed: write outside workspace was permitted")

    @staticmethod
    def capabilities() -> BackendCapabilities:
        return BackendCapabilities(
            backend_type="seatbelt_darwin",
            isolation_level="os_light",
            supports_offline_nic_removal=False,
            supports_cgroup_v2_memory_current=False,
            supports_snapshot_resume=False,
            supports_enforced_egress_gateway=True,
            supports_host_bind_mounts=True,
            vault_reachability="loopback",
        )

    async def create(self, spec: SandboxSpec) -> str:
        for mount in spec.mounts:
            if mount.kind != "bind" or not mount.read_only:
                raise SandboxUnavailableError(
                    "SeatbeltDarwinBackend only supports read-only bind mounts"
                )
        return await super().create(spec)

    async def exec(
        self,
        handle_id: str,
        argv: Sequence[str],
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
    ) -> ExecResult:
        del no_change_timeout_sec
        handle = self._get_handle(handle_id)
        if not argv:
            raise ValueError("exec argv must not be empty")
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive")

        extra_read_paths: list[str] = []
        for mount in handle.spec.mounts:
            if mount.kind != "bind" or not mount.read_only:
                raise SandboxUnavailableError(
                    "SeatbeltDarwinBackend only supports read-only bind mounts"
                )
            extra_read_paths.append(mount.source)

        profile_text = build_sbpl_profile(
            handle.workspace_dir,
            network_mode=handle.spec.network_mode,
            denied_paths=handle.spec.denied_paths,
            proxy_port=handle.spec.effective_proxy_port(),
            extra_read_paths=extra_read_paths,
        )
        env = self._build_child_env(handle, command_id)
        with tempfile.TemporaryDirectory(prefix="corsi-sb-") as tmpdir:
            profile_path = Path(tmpdir) / "profile.sb"
            profile_path.write_text(profile_text, encoding="utf-8")
            return await self._exec_wrapped(
                handle,
                [self._sandbox_exec_bin, "-f", str(profile_path), *argv],
                command_id=command_id,
                timeout_sec=timeout_sec,
                env=env,
                stderr_validator=_validate_seatbelt_stderr,
            )

    async def open_stdio(
        self,
        handle_id: str,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> StdioStream:
        """Open a bidirectional Seatbelt-wrapped stdio stream inside handle_id."""
        handle = self._get_handle(handle_id)
        if not argv:
            raise ValueError("open_stdio argv must not be empty")
        extra_read_paths: list[str] = []
        for mount in handle.spec.mounts:
            if mount.kind != "bind" or not mount.read_only:
                raise SandboxUnavailableError("SeatbeltDarwinBackend only supports read-only bind mounts")
            extra_read_paths.append(mount.source)
        profile_text = build_sbpl_profile(
            handle.workspace_dir,
            network_mode=handle.spec.network_mode,
            denied_paths=handle.spec.denied_paths,
            proxy_port=handle.spec.effective_proxy_port(),
            extra_read_paths=extra_read_paths,
        )
        child_env = self._build_child_env(handle, "stdio")
        if env:
            child_env.update({str(k): str(v) for k, v in env.items() if str(k) not in ("HOME", "TMPDIR")})
        tmpdir = tempfile.TemporaryDirectory(prefix="corsi-sb-stdio-")
        try:
            profile_path = Path(tmpdir.name) / "profile.sb"
            profile_path.write_text(profile_text, encoding="utf-8")
            return await self._open_stdio_wrapped(
                handle,
                [self._sandbox_exec_bin, "-f", str(profile_path), *argv],
                env=child_env,
                cleanup=tmpdir.cleanup,
            )
        except BaseException:
            tmpdir.cleanup()
            raise
