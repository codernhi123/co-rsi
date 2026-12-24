# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Linux OS-light sandbox backend built on bubblewrap (bwrap) + seccomp + nftables."""

from __future__ import annotations

import asyncio
import inspect
import os
import platform as _platform
import posixpath
import shutil
import struct
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from corsi.contracts.acp import StdioStream
from corsi.substrate.sandbox.egress import (
    render_nftables_egress_rules as render_nftables_rules,
)

from .posix_light import PosixLightSandboxBase
from .protocol import (
    BackendCapabilities,
    ExecResult,
    IsolationLevel,
    MountSpec,
    SandboxSpec,
    SandboxUnavailableError,
)

__all__ = [
    "BwrapLinuxBackend",
    "build_bwrap_argv",
    "build_bwrap_egress_bridge_argv",
    "build_seccomp_spec",
    "compile_seccomp_bpf",
    "render_nftables_rules",
]

_DEFAULT_APPARMOR_USERNS_PATH = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
_BPF_LD_W_ABS = 0x20
_BPF_JMP_JEQ_K = 0x15
_BPF_RET_K = 0x06
_SECCOMP_RET_ALLOW = 0x7FFF0000
_SECCOMP_RET_ERRNO_EPERM = 0x00050001
_AF_UNIX = 1
_ARCH_SYSCALL_TABLE: dict[str, tuple[int, tuple[int, ...], int]] = {
    "x86_64": (0xC000003E, (425, 426, 427, 101, 165, 166), 41),
    "amd64": (0xC000003E, (425, 426, 427, 101, 165, 166), 41),
    "aarch64": (0xC00000B7, (425, 426, 427, 117, 40, 39), 198),
    "arm64": (0xC00000B7, (425, 426, 427, 117, 40, 39), 198),
}
_BLOCKED_SYSCALLS: tuple[str, ...] = (
    "socket(AF_UNIX)",
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
    "ptrace",
    "mount",
    "umount2",
)


def build_seccomp_spec() -> dict[str, Any]:
    """Return explicit seccomp Stage-2 hardening metadata (PR_SET_NO_NEW_PRIVS, PR_SET_DUMPABLE=0, denylist)."""
    return {
        "prctl": {
            "PR_SET_NO_NEW_PRIVS": 1,
            "PR_SET_DUMPABLE": 0,
        },
        "default_action": "SCMP_ACT_ALLOW",
        "blocked_syscalls": list(_BLOCKED_SYSCALLS),
        "rules": [
            {
                "syscall": "socket",
                "arg0": "AF_UNIX",
                "action": "SCMP_ACT_ERRNO(EPERM)",
                "reason": "compensates_landlock_af_unix_blindspot",
            },
            {"syscall": "io_uring_setup", "action": "SCMP_ACT_ERRNO(EPERM)"},
            {"syscall": "io_uring_enter", "action": "SCMP_ACT_ERRNO(EPERM)"},
            {"syscall": "io_uring_register", "action": "SCMP_ACT_ERRNO(EPERM)"},
            {"syscall": "ptrace", "action": "SCMP_ACT_ERRNO(EPERM)"},
            {"syscall": "mount", "action": "SCMP_ACT_ERRNO(EPERM)"},
            {"syscall": "umount2", "action": "SCMP_ACT_ERRNO(EPERM)"},
        ],
    }


def compile_seccomp_bpf(machine: str | None = None, *, allow_af_unix: bool = False) -> bytes:
    """Compile the Stage-2 seccomp policy into a classic BPF program binary."""
    arch_name = (_platform.machine() if machine is None else machine).strip().lower()
    entry = _ARCH_SYSCALL_TABLE.get(arch_name)
    if entry is None:
        raise SandboxUnavailableError(f"Unsupported architecture for seccomp BPF: {arch_name!r}")
    audit_arch, blocked_nrs, socket_nr = entry
    blocked_count = len(blocked_nrs)
    arch_fail_jump = blocked_count + (2 if allow_af_unix else 5)
    syscall_fail_offset = 0 if allow_af_unix else 3
    instructions: list[tuple[int, int, int, int]] = [
        (_BPF_LD_W_ABS, 0, 0, 4),
        (_BPF_JMP_JEQ_K, 0, arch_fail_jump, audit_arch),
        (_BPF_LD_W_ABS, 0, 0, 0),
    ]
    for idx, nr in enumerate(blocked_nrs):
        instructions.append((_BPF_JMP_JEQ_K, (blocked_count - idx) + syscall_fail_offset, 0, nr))
    if not allow_af_unix:
        instructions.extend(
            [
                (_BPF_JMP_JEQ_K, 0, 2, socket_nr),
                (_BPF_LD_W_ABS, 0, 0, 16),
                (_BPF_JMP_JEQ_K, 1, 0, _AF_UNIX),
            ]
        )
    instructions.extend(
        [
            (_BPF_RET_K, 0, 0, _SECCOMP_RET_ALLOW),
            (_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO_EPERM),
        ]
    )
    return b"".join(struct.pack("<HBBI", code, jt, jf, k) for code, jt, jf, k in instructions)


def _write_seccomp_pipe(bpf_bytes: bytes) -> int:
    read_fd, write_fd = os.pipe()
    try:
        view = memoryview(bpf_bytes)
        offset = 0
        while offset < len(view):
            written = os.write(write_fd, view[offset:])
            if written <= 0:
                raise OSError("Short write to seccomp pipe")
            offset += written
    except BaseException:
        os.close(read_fd)
        raise
    finally:
        os.close(write_fd)
    return read_fd


def _ancestor_dirs_inside_workspace(workspace: PurePosixPath, target: PurePosixPath) -> list[PurePosixPath]:
    try:
        rel = target.relative_to(workspace)
    except ValueError:
        return []
    ancestors: list[PurePosixPath] = []
    cur = workspace
    for part in rel.parts[:-1]:
        cur = cur / part
        ancestors.append(cur)
    return ancestors


def build_bwrap_argv(
    spec: SandboxSpec,
    workspace_dir: str | Path,
    argv: Sequence[str],
    *,
    seccomp_fd: int | None = None,
    bwrap_bin: str = "/usr/bin/bwrap",
    denied_paths: Sequence[str] = (),
) -> list[str]:
    """Build Stage-1 bubblewrap CLI argv with root RO bind, workspace RW bind, denied masks, and namespaces."""
    if not argv:
        raise ValueError("argv must not be empty")
    ws_str = str(workspace_dir)
    ws_posix = PurePosixPath(ws_str)
    cmd: list[str] = [
        bwrap_bin,
        "--ro-bind",
        "/",
        "/",
        "--dev",
        "/dev",
        "--bind",
        ws_str,
        ws_str,
    ]
    combined_denied: list[str] = []
    for raw_path in (*spec.denied_paths, *denied_paths):
        p_str = str(raw_path).strip()
        if not p_str:
            continue
        raw_posix = PurePosixPath(p_str)
        # Anchor relative denied paths inside workspace_dir rather than host CWD.
        resolved_posix = raw_posix if raw_posix.is_absolute() else ws_posix / raw_posix
        norm_str = posixpath.normpath(resolved_posix.as_posix())
        if norm_str not in combined_denied:
            combined_denied.append(norm_str)

    pinned_ancestors: set[str] = set()
    for denied in combined_denied:
        for ancestor in _ancestor_dirs_inside_workspace(ws_posix, PurePosixPath(denied)):
            anc_str = ancestor.as_posix()
            if anc_str not in pinned_ancestors and os.path.isdir(anc_str):
                pinned_ancestors.add(anc_str)
                cmd.extend(["--ro-bind", anc_str, anc_str])
        cmd.extend(["--ro-bind", "/dev/null", denied])

    for item in spec.mounts:
        target_str = str(item.target).strip()
        if target_str:
            flag = "--ro-bind" if item.read_only else "--bind"
            cmd.extend([flag, str(item.source), target_str])

    cmd.extend(["--unshare-user", "--unshare-pid"])
    if spec.network_mode == "no-network":
        cmd.append("--unshare-net")
    cmd.extend(["--die-with-parent", "--new-session", "--chdir", ws_str])
    if seccomp_fd is not None:
        cmd.extend(["--seccomp", str(seccomp_fd)])
    cmd.append("--")
    cmd.extend(argv)
    return cmd


def build_bwrap_egress_bridge_argv(
    spec: SandboxSpec,
    workspace_dir: str | Path,
    argv: Sequence[str],
    *,
    uds_path: str | Path,
    listen_port: int = 18080,
    seccomp_fd: int | None = None,
    bwrap_bin: str = "/usr/bin/bwrap",
    socat_bin: str = "/usr/bin/socat",
    denied_paths: Sequence[str] = (),
) -> list[str]:
    """Build bubblewrap argv keeping --unshare-net active via a per-session Unix socket bridge."""
    import shlex

    uds_str = str(uds_path)
    inner_shell = (
        f"{shlex.quote(socat_bin)} TCP-LISTEN:{int(listen_port)},bind=127.0.0.1,fork,reuseaddr "
        f"UNIX-CONNECT:{shlex.quote(uds_str)} >/dev/null 2>&1 & "
        "BRIDGE_PID=$!; trap 'kill $BRIDGE_PID 2>/dev/null || true' EXIT; "
        'exec "$@"'
    )
    bridged_argv = ["/bin/sh", "-c", inner_shell, "corsi-bwrap-bridge", *argv]
    bridge_spec = SandboxSpec(
        run_id=spec.run_id,
        execution_id=spec.execution_id,
        role=spec.role,
        isolation_level=spec.isolation_level,
        network_mode="no-network",
        cpu_quota_cores=spec.cpu_quota_cores,
        memory_limit_bytes=spec.memory_limit_bytes,
        pids_limit=spec.pids_limit,
        allowed_domains=spec.allowed_domains,
        env_whitelist=spec.env_whitelist,
        denied_paths=spec.denied_paths,
        proxy_port=spec.proxy_port,
        mounts=(*spec.mounts, MountSpec(source=uds_str, target=uds_str, read_only=False)),
    )
    return build_bwrap_argv(
        bridge_spec,
        workspace_dir,
        bridged_argv,
        seccomp_fd=seccomp_fd,
        bwrap_bin=bwrap_bin,
        denied_paths=denied_paths,
    )


class BwrapLinuxBackend(PosixLightSandboxBase):
    """SandboxBackend using Linux bubblewrap + seccomp metadata + nftables policy."""

    _backend_type = "bwrap_linux"
    _workspace_prefix = "corsi-bwrap-"
    _realpath_workspace = False
    _default_path = "/usr/local/bin:/usr/bin:/bin"

    def __init__(
        self,
        *,
        bwrap_bin: str | None = None,
        platform: str | None = None,
        runner: Callable[..., Any] | None = None,
        verify_exec_probe: Callable[..., Any] | None = None,
        memory_reader: Callable[..., int | None] | None = None,
        cgroup_base: Path | None = None,
        workspace_root: Path | None = None,
        apparmor_userns_path: Path | None = None,
        enable_seccomp: bool = True,
        enable_socat_egress: bool = False,
        socat_bin: str | None = None,
        egress_uds_path: str | Path | None = None,
        event_log: Any = None,
    ) -> None:
        super().__init__(
            platform=platform,
            verify_exec_probe=verify_exec_probe,
            workspace_root=workspace_root,
            event_log=event_log,
        )
        self._bwrap_bin = bwrap_bin if bwrap_bin is not None else (shutil.which("bwrap") or "/usr/bin/bwrap")
        self._runner = runner
        self._memory_reader = memory_reader
        self._cgroup_base = Path(cgroup_base) if cgroup_base is not None else None
        self._apparmor_userns_path = (
            Path(apparmor_userns_path) if apparmor_userns_path is not None else _DEFAULT_APPARMOR_USERNS_PATH
        )
        self._enable_seccomp = bool(enable_seccomp)
        self._enable_socat_egress = bool(enable_socat_egress)
        self._socat_bin = socat_bin if socat_bin is not None else (shutil.which("socat") or "/usr/bin/socat")
        self._egress_uds_path = Path(egress_uds_path) if egress_uds_path is not None else None

    def _has_socat_bridge(self) -> bool:
        if not self._enable_socat_egress or self._egress_uds_path is None:
            return False
        return Path(self._socat_bin).is_file() or shutil.which(self._socat_bin) is not None

    def _read_memory(self, handle_id: str) -> int | None:
        if self._memory_reader is not None:
            try:
                sig = inspect.signature(self._memory_reader)
                value = self._memory_reader(handle_id) if len(sig.parameters) >= 1 else self._memory_reader()
            except (TypeError, ValueError):
                value = self._memory_reader(handle_id)
            return int(value) if value is not None else None
        if self._cgroup_base is None:
            return None
        for candidate in (self._cgroup_base / handle_id / "memory.current", self._cgroup_base / "memory.current"):
            if candidate.is_file():
                try:
                    return int(candidate.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    return None
        return None

    async def preflight(self, required_level: IsolationLevel) -> None:
        if required_level != "os_light":
            raise SandboxUnavailableError(f"BwrapLinuxBackend only supports 'os_light', got {required_level!r}")
        target_platform = self._current_platform()
        if not target_platform.startswith("linux"):
            raise SandboxUnavailableError(f"BwrapLinuxBackend requires Linux, got {target_platform!r}")

        bwrap_exists = Path(self._bwrap_bin).is_file() or shutil.which(self._bwrap_bin) is not None
        if not bwrap_exists:
            raise SandboxUnavailableError(f"bwrap binary not found at {self._bwrap_bin!r}")

        if self._apparmor_userns_path.is_file():
            try:
                restrict_val = self._apparmor_userns_path.read_text(encoding="utf-8").strip()
            except OSError:
                restrict_val = ""
            if restrict_val == "1":
                raise SandboxUnavailableError(
                    "AppArmor restricts unprivileged user namespaces (apparmor_restrict_unprivileged_userns=1)"
                )

        await self._run_verify_probe()

    async def _run_verify_probe(self) -> None:
        if await self._run_custom_verify_probe("bwrap"):
            return

        probe_spec = SandboxSpec(
            run_id="preflight",
            execution_id=f"probe-{uuid.uuid4().hex[:8]}",
            role="verifier",
            isolation_level="os_light",
            network_mode="no-network",
            cpu_quota_cores=1,
            memory_limit_bytes=64 * 1024 * 1024,
            pids_limit=64,
        )
        with tempfile.TemporaryDirectory(prefix="corsi-bwrap-probe-") as tmpdir:
            seccomp_fd: int | None = None
            pass_fds: tuple[int, ...] = ()
            if self._runner is None and self._enable_seccomp and sys.platform.startswith("linux"):
                seccomp_fd = _write_seccomp_pipe(compile_seccomp_bpf())
                pass_fds = (seccomp_fd,)
            probe_cmd = build_bwrap_argv(
                probe_spec,
                tmpdir,
                ["/bin/sh", "-c", "echo ok && (! touch /corsi_ro_probe 2>/dev/null)"],
                seccomp_fd=seccomp_fd,
                bwrap_bin=self._bwrap_bin,
            )
            if self._runner is not None:
                try:
                    res = self._runner(probe_cmd, cwd=tmpdir, timeout_sec=5.0)
                    if inspect.isawaitable(res):
                        res = await res
                except SandboxUnavailableError:
                    raise
                except Exception as exc:
                    raise SandboxUnavailableError(f"bwrap verify_exec probe failed: {exc}") from exc
                exit_code = res.get("exit_code", 1) if isinstance(res, dict) else getattr(res, "exit_code", 1)
                if exit_code != 0:
                    raise SandboxUnavailableError(f"bwrap verify_exec probe failed with exit_code={exit_code}")
                return

            try:
                proc = await asyncio.create_subprocess_exec(
                    *probe_cmd,
                    cwd=tmpdir,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    start_new_session=True,
                    pass_fds=pass_fds,
                )
                stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=5.0)
            except Exception as exc:
                raise SandboxUnavailableError(f"bwrap verify_exec probe execution failed: {exc}") from exc
            finally:
                if seccomp_fd is not None:
                    os.close(seccomp_fd)
            stdout = stdout_b.decode("utf-8", errors="replace")
            stderr = stderr_b.decode("utf-8", errors="replace")
            if proc.returncode != 0 or "ok" not in stdout:
                raise SandboxUnavailableError(
                    f"bwrap verify_exec probe failed (rc={proc.returncode}): {stderr.strip()}"
                )

    def capabilities(self) -> BackendCapabilities:
        return BackendCapabilities(
            backend_type="bwrap_linux",
            isolation_level="os_light",
            supports_offline_nic_removal=False,
            supports_cgroup_v2_memory_current=True,
            supports_snapshot_resume=False,
            supports_enforced_egress_gateway=self._has_socat_bridge(),
            supports_host_bind_mounts=True,
            vault_reachability="loopback",
        )

    async def create(self, spec: SandboxSpec) -> str:
        if spec.network_mode == "egress-gateway" and not self._has_socat_bridge():
            raise SandboxUnavailableError(
                "BwrapLinuxBackend cannot kernel-enforce 'egress-gateway' without privileged netns/nftables "
                "or socat bridge; use network_mode='no-network' or the container profile"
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

        env = self._build_child_env(handle, command_id)
        is_egress = handle.spec.network_mode == "egress-gateway"
        if is_egress and not self._has_socat_bridge():
            raise SandboxUnavailableError(
                "BwrapLinuxBackend cannot kernel-enforce 'egress-gateway' without an active socat UDS bridge"
            )
        use_seccomp = self._runner is None and self._enable_seccomp and sys.platform.startswith("linux")
        seccomp_fd = _write_seccomp_pipe(compile_seccomp_bpf(allow_af_unix=is_egress)) if use_seccomp else None
        pass_fds: tuple[int, ...] = (seccomp_fd,) if seccomp_fd is not None else ()
        try:
            if is_egress:
                listen_port = handle.spec.effective_proxy_port() or 18080
                proxy_url = f"http://127.0.0.1:{listen_port}"
                env["HTTP_PROXY"] = proxy_url
                env["HTTPS_PROXY"] = proxy_url
                env["CORSI_EGRESS_PROXY"] = proxy_url
                env["OPENAI_BASE_URL"] = f"{proxy_url}/v1"
                cmd = build_bwrap_egress_bridge_argv(
                    handle.spec,
                    handle.workspace_dir,
                    argv,
                    uds_path=str(self._egress_uds_path),
                    listen_port=listen_port,
                    seccomp_fd=seccomp_fd,
                    bwrap_bin=self._bwrap_bin,
                    socat_bin=self._socat_bin,
                )
            else:
                cmd = build_bwrap_argv(
                    handle.spec,
                    handle.workspace_dir,
                    argv,
                    seccomp_fd=seccomp_fd,
                    bwrap_bin=self._bwrap_bin,
                )

            if self._runner is not None:
                started = time.monotonic()
                res = self._runner(cmd, cwd=str(handle.workspace_dir), env=env, timeout_sec=timeout_sec)
                if inspect.isawaitable(res):
                    res = await res
                duration_ms = int((time.monotonic() - started) * 1000)
                result = ExecResult(
                    command_id=command_id,
                    exit_code=int(res.get("exit_code", 1)),
                    stdout=str(res.get("stdout", "")),
                    stderr=str(res.get("stderr", "")),
                    duration_ms=duration_ms,
                    peak_memory_bytes=self._read_memory(handle_id),
                    timed_out=bool(res.get("timed_out", False)),
                )
                self._record_exec_event(handle, result)
                return result

            return await self._exec_wrapped(
                handle,
                cmd,
                command_id=command_id,
                timeout_sec=timeout_sec,
                env=env,
                pass_fds=pass_fds,
            )
        finally:
            if seccomp_fd is not None:
                os.close(seccomp_fd)

    async def open_stdio(
        self,
        handle_id: str,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> StdioStream:
        """Open a bidirectional bwrap-wrapped stdio stream inside handle_id."""
        handle = self._get_handle(handle_id)
        if not argv:
            raise ValueError("open_stdio argv must not be empty")
        child_env = self._build_child_env(handle, "stdio")
        if env:
            child_env.update({str(k): str(v) for k, v in env.items() if str(k) not in ("HOME", "TMPDIR")})
        is_egress = handle.spec.network_mode == "egress-gateway"
        if is_egress and not self._has_socat_bridge():
            raise SandboxUnavailableError(
                "BwrapLinuxBackend cannot kernel-enforce 'egress-gateway' without an active socat UDS bridge"
            )
        use_seccomp = self._runner is None and self._enable_seccomp and sys.platform.startswith("linux")
        seccomp_fd = _write_seccomp_pipe(compile_seccomp_bpf(allow_af_unix=is_egress)) if use_seccomp else None
        try:
            pass_fds: tuple[int, ...] = (seccomp_fd,) if seccomp_fd is not None else ()
            if is_egress:
                listen_port = handle.spec.effective_proxy_port() or 18080
                proxy_url = f"http://127.0.0.1:{listen_port}"
                child_env["HTTP_PROXY"] = proxy_url
                child_env["HTTPS_PROXY"] = proxy_url
                child_env["CORSI_EGRESS_PROXY"] = proxy_url
                child_env["OPENAI_BASE_URL"] = f"{proxy_url}/v1"
                cmd = build_bwrap_egress_bridge_argv(
                    handle.spec,
                    handle.workspace_dir,
                    argv,
                    uds_path=str(self._egress_uds_path),
                    listen_port=listen_port,
                    seccomp_fd=seccomp_fd,
                    bwrap_bin=self._bwrap_bin,
                    socat_bin=self._socat_bin,
                )
            else:
                cmd = build_bwrap_argv(
                    handle.spec,
                    handle.workspace_dir,
                    argv,
                    seccomp_fd=seccomp_fd,
                    bwrap_bin=self._bwrap_bin,
                )

            return await self._open_stdio_wrapped(handle, cmd, env=child_env, pass_fds=pass_fds)
        finally:
            if seccomp_fd is not None:
                os.close(seccomp_fd)
