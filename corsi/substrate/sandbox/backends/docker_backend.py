# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Docker sandbox backend supporting runc and gVisor runsc."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import inspect
import io
import json
import logging
import os
import posixpath
import re
import shutil
import struct
import tarfile
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from corsi.contracts.acp import SpawnSpec, StdioStream
from corsi.substrate.acp.stdio import SubprocessStdioStream
from corsi.substrate.sandbox.docker_api import DockerAPI, DockerError, DockerResponseTooLarge
from corsi.substrate.sandbox.errors import SandboxError
from corsi.substrate.sandbox.payload import relative_path

from .protocol import (
    BackendCapabilities,
    BackendCapacity,
    CopyOutRejected,
    ExecResult,
    IsolationLevel,
    MountSpec,
    SandboxSpec,
    SandboxUnavailableError,
    cpu_quota_env,
    sanitize_copy_out_tar,
)

__all__ = [
    "TOOL_MOUNT_PATH_PREFIX",
    "TOOL_MOUNT_TARGET",
    "DockerSandboxBackend",
    "build_hardened_host_config",
    "confirm_container_absent",
    "delete_docker_resource_and_confirm",
    "kill_container_and_confirm",
    "upload_container_archive",
    "verify_docker_runtime",
]

_CONTAINER_NAME_RE = re.compile(r"[^a-zA-Z0-9_.-]+")
_ALLOWED_LEVELS: tuple[str, ...] = ("runc", "runsc")
TOOL_MOUNT_TARGET = "/opt/corsi-harness"
TOOL_MOUNT_PATH_PREFIX = "/opt/corsi-harness/bin:/opt/corsi-harness"


def _validate_tool_mount(tool_mount: str | Path) -> str:
    raw = str(tool_mount) if isinstance(tool_mount, Path) else tool_mount
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise ValueError(f"tool_mount must be a non-empty NUL-free path, got {tool_mount!r}")
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError(f"tool_mount must be an absolute directory path, got {tool_mount!r}")
    resolved = path.resolve()
    if not resolved.exists() or not resolved.is_dir():
        raise ValueError(f"tool_mount must be an existing directory, got {tool_mount!r}")
    return str(resolved)


def _has_runsc_runtime(info: Any) -> bool:
    runtimes = info.get("Runtimes") if isinstance(info, dict) else None
    return isinstance(runtimes, dict) and "runsc" in runtimes and runtimes["runsc"] is not None


def verify_docker_runtime(engine: Any, runtime: Literal["runc", "runsc"]) -> dict[str, Any]:
    """Verify Docker runtime availability via /info when 'runsc'; fail closed without fallback."""
    if runtime not in _ALLOWED_LEVELS:
        raise SandboxUnavailableError(f"Unsupported Docker runtime: {runtime!r}")
    if runtime != "runsc":
        return {}
    try:
        info = engine.json("GET", "/info")
    except (DockerError, OSError, ValueError, RuntimeError) as exc:
        raise SandboxUnavailableError(f"Docker daemon unreachable during runtime check: {exc}") from exc
    if not _has_runsc_runtime(info):
        raise SandboxUnavailableError("runsc runtime unavailable; silent fallback to runc is forbidden")
    return info if isinstance(info, dict) else {}


def build_hardened_host_config(
    *,
    network_mode: str,
    runtime: Literal["runc", "runsc"] = "runc",
    memory_bytes: int,
    pids_limit: int,
    nano_cpus: int | None = None,
    mounts: Sequence[dict[str, Any]] | None = (),
    init: bool | None = True,
    log_config: dict[str, Any] | None = None,
    readonly_rootfs: bool = False,
    tmpfs: Mapping[str, str] | None = None,
    sysctls: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Build hardened Docker HostConfig shared by Broker gateway/task containers and DockerSandboxBackend."""
    host_config: dict[str, Any] = {
        "CapDrop": ["ALL"],
        "SecurityOpt": ["no-new-privileges"],
        "NetworkMode": network_mode,
        "Memory": memory_bytes,
        "PidsLimit": pids_limit,
    }
    if init is not None:
        host_config["Init"] = init
    if nano_cpus is not None:
        host_config["NanoCpus"] = nano_cpus
    if runtime == "runsc":
        host_config["Runtime"] = "runsc"
    if readonly_rootfs:
        host_config["ReadonlyRootfs"] = True
    if tmpfs is not None:
        host_config["Tmpfs"] = dict(tmpfs)
    if sysctls is not None:
        host_config["Sysctls"] = dict(sysctls)
    if mounts is not None:
        host_config["Mounts"] = [dict(mount) for mount in mounts]
    if log_config is not None:
        host_config["LogConfig"] = dict(log_config)
    return host_config


def confirm_container_absent(engine: Any, container_ref: str) -> bool:
    """Confirm a Docker container is absent (HTTP 404) without masking unexpected errors."""
    cid = quote(container_ref, safe="")
    try:
        engine.json("GET", f"/containers/{cid}/json")
    except DockerError as exc:
        if exc.status == 404:
            return True
        raise
    return False


def upload_container_archive(
    engine: Any,
    container_ref: str,
    tar_stream: bytes,
    *,
    dest_dir: str,
) -> None:
    """Upload a tar archive stream into an absolute container destination directory."""
    clean_dest = _validate_dest_dir(dest_dir)
    cid = quote(container_ref, safe="")
    engine.request("PUT", f"/containers/{cid}/archive?path={quote(clean_dest, safe='/')}", tar_stream, archive=True)


def kill_container_and_confirm(
    engine: Any,
    container_ref: str,
    *,
    timeout_sec: float = 5.0,
    inspector: Callable[[], dict[str, Any] | None] | None = None,
) -> bool:
    """Send SIGKILL to a Docker container and wait until it reports non-running."""
    cid = quote(container_ref, safe="")
    try:
        engine.json("POST", f"/containers/{cid}/kill")
    except DockerError as exc:
        if exc.status != 404:
            raise
    deadline = time.monotonic() + timeout_sec
    while True:
        if inspector is not None:
            state = inspector()
        else:
            try:
                state = engine.json("GET", f"/containers/{cid}/json")
            except DockerError as exc:
                if exc.status == 404:
                    return True
                raise
        if state is None or not state.get("State", {}).get("Running"):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


def delete_docker_resource_and_confirm(
    engine: Any,
    resource_ref: str,
    *,
    kind: Literal["containers", "networks"] = "containers",
    inspector: Callable[[], dict[str, Any] | None] | None = None,
) -> bool:
    """Force-delete a Docker container or network and confirm it is absent."""
    rid = quote(resource_ref, safe="")
    suffix = "?force=1&v=1" if kind == "containers" else ""
    try:
        engine.request("DELETE", f"/{kind}/{rid}{suffix}")
    except DockerError as exc:
        if exc.status != 404:
            raise
    if inspector is not None:
        return inspector() is None
    if kind == "containers":
        return confirm_container_absent(engine, resource_ref)
    try:
        engine.json("GET", f"/networks/{rid}")
    except DockerError as exc:
        if exc.status == 404:
            return True
        raise
    return False


@dataclass
class _DockerHandle:
    handle_id: str
    container_id: str
    spec: SandboxSpec
    image: str
    working_dir: str = "/tmp/workspace"
    active_streams: list[StdioStream] = field(default_factory=list)


def _validate_dest_dir(dest_dir: str) -> str:
    if not isinstance(dest_dir, str) or not dest_dir or "\x00" in dest_dir:
        raise ValueError(f"Invalid destination directory: {dest_dir!r}")
    posix = PurePosixPath(dest_dir)
    if not posix.is_absolute() or ".." in posix.parts:
        raise ValueError(f"Destination directory must be canonical absolute POSIX path: {dest_dir!r}")
    return posix.as_posix()


def _decode_docker_exec_output(raw: bytes) -> tuple[str, str]:
    """Decode Docker multiplexed stream frames into (stdout, stderr), falling back to plain text."""
    if not raw:
        return "", ""
    offset = 0
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    valid_frames = True
    while offset < len(raw):
        if offset + 8 > len(raw):
            valid_frames = False
            break
        channel, pad1, pad2, size = struct.unpack_from(">BBHI", raw, offset)
        if channel not in (0, 1, 2) or pad1 != 0 or pad2 != 0:
            valid_frames = False
            break
        payload_start = offset + 8
        payload_end = payload_start + size
        if payload_end > len(raw):
            valid_frames = False
            break
        chunk = raw[payload_start:payload_end]
        if channel == 2:
            stderr_buf.extend(chunk)
        else:
            stdout_buf.extend(chunk)
        offset = payload_end
    if valid_frames and offset == len(raw):
        return (
            stdout_buf.decode("utf-8", errors="replace"),
            stderr_buf.decode("utf-8", errors="replace"),
        )
    return raw.decode("utf-8", errors="replace"), ""


def _mounts_from_spec(spec_mounts: Sequence[MountSpec]) -> list[dict[str, Any]]:
    mounts: list[dict[str, Any]] = []
    for item in spec_mounts:
        target = _validate_dest_dir(item.target)
        entry: dict[str, Any] = {
            "Type": item.kind,
            "Target": target,
            "ReadOnly": bool(item.read_only),
        }
        if item.kind == "bind" or item.source:
            entry["Source"] = item.source
        mounts.append(entry)
    return mounts


def _inject_egress_spec_env(merged_env: dict[str, str], spec: SandboxSpec) -> list[str]:
    extra_hosts: list[str] = []
    endpoint = spec.effective_egress_endpoint()
    if spec.network_mode != "egress-gateway" or not endpoint:
        return extra_hosts
    merged_env.setdefault("HTTP_PROXY", endpoint)
    merged_env.setdefault("HTTPS_PROXY", endpoint)
    merged_env.setdefault("http_proxy", endpoint)
    merged_env.setdefault("https_proxy", endpoint)
    # Proxying the vault's own /v1 requests sends absolute-form URLs to
    # the generic proxy handler instead of the metered model handler.
    authority = urlsplit(endpoint).netloc
    if authority and "no_proxy" not in merged_env and "NO_PROXY" not in merged_env:
        merged_env["no_proxy"] = authority
        merged_env["NO_PROXY"] = authority
    base_v1 = f"{endpoint.rstrip('/')}/v1"
    merged_env.setdefault("OPENAI_BASE_URL", base_v1)
    merged_env.setdefault("ANTHROPIC_BASE_URL", endpoint.rstrip("/"))
    if spec.egress_token:
        merged_env.setdefault("OPENAI_API_KEY", spec.egress_token)
        merged_env.setdefault("ANTHROPIC_API_KEY", spec.egress_token)
        merged_env.setdefault("CORSI_EGRESS_TOKEN", spec.egress_token)
    else:
        merged_env.setdefault("OPENAI_API_KEY", "task-local-placeholder")
    if "host.docker.internal" in endpoint:
        extra_hosts.append("host.docker.internal:host-gateway")
    return extra_hosts


def _resolve_copy_out_target(working_dir: str, requested_path: str) -> tuple[str, str | None]:
    if not isinstance(requested_path, str) or not requested_path or "\x00" in requested_path:
        raise ValueError(f"Invalid copy_out path: {requested_path!r}")
    if requested_path.startswith("/"):
        posix = PurePosixPath(requested_path)
        if ".." in posix.parts:
            raise ValueError(f"Invalid copy_out path: {requested_path!r}")
        clean_abs = posix.as_posix()
        stripped = clean_abs.lstrip("/")
        if not stripped:
            return "/", "."
        return clean_abs, relative_path(stripped)
    stripped = requested_path.strip()
    if stripped in (".", "./"):
        return f"{working_dir.rstrip('/')}/.", "."
    rel = relative_path(stripped)
    return posixpath.join(working_dir, rel), rel


def _rewrite_member_name(
    norm: str,
    requested_rel: str,
    ws_base: str,
    base: str,
    is_single_file: bool,
) -> str | None:
    if requested_rel == ".":
        if norm in ("", ".") or (ws_base and norm == ws_base):
            return None
        if ws_base and norm.startswith(f"{ws_base}/"):
            trimmed = norm.removeprefix(f"{ws_base}/")
            return trimmed or None
        return norm
    if is_single_file and norm == base:
        return requested_rel
    if norm == base:
        return None
    if norm.startswith(f"{base}/"):
        return f"{requested_rel}/{norm.removeprefix(f'{base}/')}"
    return norm or None


def _rewrite_copy_out_archive(raw_tar: bytes, requested_rel: str | None, working_dir: str) -> bytes:
    if requested_rel is None:
        return raw_tar
    extracted: list[tuple[tarfile.TarInfo, bytes | None]] = []
    with tarfile.open(fileobj=io.BytesIO(raw_tar), mode="r:*") as src:
        for member in src:
            fileobj = src.extractfile(member) if member.isfile() else None
            data = fileobj.read() if fileobj is not None else None
            extracted.append((member, data))

    ws_base = PurePosixPath(working_dir).name
    base = PurePosixPath(requested_rel).name if requested_rel != "." else "."
    is_single_file = len(extracted) == 1 and extracted[0][0].isfile()

    out_buf = io.BytesIO()
    with tarfile.open(fileobj=out_buf, mode="w") as dst:
        for member, data in extracted:
            norm = member.name.lstrip("./")
            new_name = _rewrite_member_name(norm, requested_rel, ws_base, base, is_single_file)
            if not new_name:
                continue
            cloned = copy.copy(member)
            cloned.name = new_name
            dst.addfile(cloned, io.BytesIO(data) if data is not None else None)
    return out_buf.getvalue()


def _merge_tar_archives(archives: Sequence[bytes]) -> bytes:
    """Combine multiple tar byte streams into one tar stream for unified sanitization."""
    if len(archives) == 1:
        return archives[0]
    merged = io.BytesIO()
    with tarfile.open(fileobj=merged, mode="w") as dst:
        for raw in archives:
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as src:
                for member in src:
                    fileobj = src.extractfile(member) if member.isfile() else None
                    dst.addfile(member, fileobj)
    return merged.getvalue()


def _validate_snapshot_id(snapshot_id: str) -> None:
    if not isinstance(snapshot_id, str) or not re.fullmatch(r"corsi-snap:snap-[0-9a-f]{16}", snapshot_id):
        raise ValueError("Invalid Docker snapshot reference")


class DockerSandboxBackend:
    """SandboxBackend backed by Docker Engine API (runc or gVisor runsc)."""

    def __init__(
        self,
        engine: Any = None,
        *,
        verify_exec_probe: Callable[..., Any] | None = None,
        memory_reader: Callable[..., int | None] | None = None,
        cgroup_base: Path | None = None,
        default_level: IsolationLevel = "runc",
        trusted_mounts: Sequence[dict[str, Any]] = (),
        tool_mount: str | Path | None = None,
        run_probe: bool = False,
        image: str = "corsi-sandbox:latest",
        egress_network: str = "corsi-egress",
        event_log: Any = None,
    ) -> None:
        self.engine = DockerAPI() if engine is None else engine
        self._verify_exec_probe = verify_exec_probe
        self._memory_reader = memory_reader
        self._cgroup_base = Path(cgroup_base) if cgroup_base is not None else None
        self._default_level: IsolationLevel = default_level
        self._active_level: IsolationLevel | None = None
        self._runsc_available = False
        self._trusted_mounts = [dict(mount) for mount in trusted_mounts]
        self._tool_mount: str | None = None
        if tool_mount is not None:
            validated_tool_mount = _validate_tool_mount(tool_mount)
            self._tool_mount = validated_tool_mount
            if any(mount.get("Target") == TOOL_MOUNT_TARGET for mount in self._trusted_mounts):
                raise ValueError(f"Duplicate mount targeting {TOOL_MOUNT_TARGET}")
            self._trusted_mounts.append(
                {
                    "Type": "bind",
                    "Source": validated_tool_mount,
                    "Target": TOOL_MOUNT_TARGET,
                    "ReadOnly": True,
                }
            )
        self._run_verify_probe = run_probe
        self._image = image
        self._egress_network = egress_network
        self._event_log = event_log
        self._handles: dict[str, _DockerHandle] = {}

    async def _engine_json_raw(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        fn = self.engine.json
        if inspect.iscoroutinefunction(fn):
            return await fn(method, path, body)
        return await asyncio.to_thread(fn, method, path, body)

    async def _engine_json(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        result = await self._engine_json_raw(method, path, body)
        return result if isinstance(result, dict) else {}

    async def _engine_request(
        self,
        method: str,
        path: str,
        body: bytes | dict[str, Any] | None = None,
        *,
        archive: bool = False,
        timeout: float | None = None,
    ) -> bytes:
        fn = self.engine.request
        req_kwargs: dict[str, Any] = {"archive": archive}
        if timeout is not None and "timeout" in inspect.signature(fn).parameters:
            req_kwargs["timeout"] = timeout
        if inspect.iscoroutinefunction(fn):
            result = await fn(method, path, body, **req_kwargs)
        else:
            result = await asyncio.to_thread(fn, method, path, body, **req_kwargs)
        if isinstance(result, bytes):
            return result
        if isinstance(result, str):
            return result.encode("utf-8")
        if result is None:
            return b""
        return json.dumps(result).encode("utf-8")

    def _read_memory(self, container_id: str) -> int | None:
        if self._memory_reader is not None:
            try:
                sig = inspect.signature(self._memory_reader)
                value = self._memory_reader(container_id) if len(sig.parameters) >= 1 else self._memory_reader()
            except (TypeError, ValueError):
                value = self._memory_reader(container_id)
            return int(value) if value is not None else None
        if self._cgroup_base is None:
            return None
        candidates = (
            self._cgroup_base / container_id / "memory.current",
            self._cgroup_base / f"docker-{container_id}.scope" / "memory.current",
            self._cgroup_base / "memory.current",
        )
        for path in candidates:
            if path.is_file():
                try:
                    return int(path.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    return None
        return None

    async def _run_probe(self, required_level: IsolationLevel) -> None:
        if self._verify_exec_probe is not None:
            try:
                outcome = self._verify_exec_probe(required_level)
                if inspect.isawaitable(outcome):
                    outcome = await outcome
            except SandboxUnavailableError:
                raise
            except Exception as exc:
                raise SandboxUnavailableError(f"Docker verify_exec probe failed: {exc}") from exc
            if outcome is False:
                raise SandboxUnavailableError("Docker verify_exec probe returned False")
            return
        if not self._run_verify_probe:
            return
        probe_spec = SandboxSpec(
            run_id="preflight",
            execution_id=f"probe-{uuid.uuid4().hex[:8]}",
            role="verifier",
            isolation_level=required_level,
            network_mode="no-network",
            cpu_quota_cores=1,
            memory_limit_bytes=64 * 1024 * 1024,
            pids_limit=64,
        )
        handle_id: str | None = None
        try:
            handle_id = await self.create(probe_spec)
            res = await self.exec(handle_id, ["/bin/echo", "ok"], command_id="preflight-probe", timeout_sec=5.0)
            if res.timed_out or res.exit_code != 0:
                raise SandboxUnavailableError(f"Docker verify_exec probe failed with exit_code={res.exit_code}")
        except SandboxUnavailableError:
            raise
        except Exception as exc:
            raise SandboxUnavailableError(f"Docker verify_exec probe failed: {exc}") from exc
        finally:
            if handle_id is not None:
                try:
                    await self.destroy(handle_id)
                except Exception as exc:
                    logging.getLogger(__name__).debug(
                        "Ignoring probe container cleanup error for %s: %s",
                        handle_id,
                        exc,
                    )

    async def preflight(self, required_level: IsolationLevel) -> None:
        if required_level not in _ALLOWED_LEVELS:
            raise SandboxUnavailableError(f"DockerSandboxBackend does not support isolation_level={required_level!r}")
        try:
            info = await self._engine_json("GET", "/info")
            version = await self._engine_json("GET", "/version")
        except (DockerError, OSError, ValueError, RuntimeError) as exc:
            raise SandboxUnavailableError(f"Docker daemon unreachable during preflight: {exc}") from exc

        has_runsc = _has_runsc_runtime(info)
        has_version = isinstance(version, dict) and bool(version.get("Version") or version.get("ApiVersion"))
        if required_level == "runsc" and (not has_runsc or not has_version):
            raise SandboxUnavailableError("runsc runtime unavailable; silent fallback to runc is forbidden")

        self._runsc_available = has_runsc and has_version
        self._active_level = required_level
        await self._run_probe(required_level)

    def capabilities(self) -> BackendCapabilities:
        level = self._active_level if self._active_level is not None else self._default_level
        is_runsc = level == "runsc"
        return BackendCapabilities(
            backend_type="docker_runsc" if is_runsc else "docker_runc",
            isolation_level=level,
            supports_offline_nic_removal=False,
            supports_cgroup_v2_memory_current=True,
            supports_snapshot_resume=True,
            supports_enforced_egress_gateway=True,
            supports_host_bind_mounts=True,
            vault_reachability="container_bridge",
        )

    async def probe_capacity(self) -> BackendCapacity:
        """Query Docker daemon info and running CO-RSI containers for node capacity headroom."""
        try:
            info = await self._engine_json("GET", "/info")
            filters = quote(json.dumps({"label": ["corsi.execution"], "status": ["running"]}), safe="")
            rows = await self._engine_json_raw("GET", f"/containers/json?filters={filters}")
        except (DockerError, OSError, ValueError) as exc:
            raise SandboxUnavailableError(f"Docker capacity probe failed: {exc}") from exc

        info_map = info if isinstance(info, Mapping) else {}
        raw_cpus = info_map.get("NCPU")
        available_cpus = (
            float(raw_cpus) if isinstance(raw_cpus, int) and not isinstance(raw_cpus, bool) and raw_cpus > 0 else None
        )
        raw_mem = info_map.get("MemTotal")
        available_mem = (
            int(raw_mem) if isinstance(raw_mem, int) and not isinstance(raw_mem, bool) and raw_mem > 0 else None
        )
        running_count = len(rows) if isinstance(rows, list) else len(self._handles)
        raw_node = info_map.get("Name") or info_map.get("ID")
        node_id = str(raw_node).strip() if isinstance(raw_node, str) and raw_node.strip() else None
        return BackendCapacity(
            backend_type=self.capabilities().backend_type,
            available_cpu_cores=available_cpus,
            available_memory_bytes=available_mem,
            active_executions=running_count,
            node_id=node_id,
            healthy=True,
        )

    async def _ensure_network(self, network_name: str) -> None:
        encoded = quote(network_name, safe="")
        try:
            await self._engine_json("GET", f"/networks/{encoded}")
            return
        except DockerError as exc:
            if exc.status != 404:
                raise
        try:
            await self._engine_json(
                "POST",
                "/networks/create",
                {"Name": network_name, "Driver": "bridge", "CheckDuplicate": True},
            )
        except DockerError as exc:
            if exc.status != 409:
                raise

    async def create(self, spec: SandboxSpec) -> str:
        if spec.isolation_level not in _ALLOWED_LEVELS:
            raise SandboxUnavailableError(
                f"DockerSandboxBackend only supports 'runc' or 'runsc', got {spec.isolation_level!r}"
            )
        if type(spec.cpu_quota_cores) is not int or spec.cpu_quota_cores < 1:
            raise ValueError(f"cpu_quota_cores must be >= 1, got {spec.cpu_quota_cores!r}")
        if type(spec.memory_limit_bytes) is not int or spec.memory_limit_bytes < 1:
            raise ValueError(f"memory_limit_bytes must be >= 1, got {spec.memory_limit_bytes!r}")
        if type(spec.pids_limit) is not int or spec.pids_limit < 1:
            raise ValueError(f"pids_limit must be >= 1, got {spec.pids_limit!r}")
        if spec.network_mode not in ("no-network", "egress-gateway"):
            raise ValueError(f"Unsupported network_mode: {spec.network_mode!r}")

        merged_env = dict(spec.env_whitelist)
        merged_env.update(cpu_quota_env(spec.cpu_quota_cores))
        extra_hosts = _inject_egress_spec_env(merged_env, spec)
        env_list = [f"{key}={val}" for key, val in merged_env.items()]

        effective_image = spec.image or self._image
        working_dir = _validate_dest_dir(spec.working_dir or "/tmp/workspace")
        network_mode = "none" if spec.network_mode == "no-network" else self._egress_network
        if network_mode not in ("none", "bridge", "host"):
            await self._ensure_network(network_mode)
        mounts = [*self._trusted_mounts, *_mounts_from_spec(spec.mounts)]
        if spec.isolation_level == "runsc" and not any(m.get("Target") == working_dir for m in mounts):
            mounts.append({"Type": "volume", "Target": working_dir})
        host_config = build_hardened_host_config(
            network_mode=network_mode,
            runtime=spec.isolation_level,  # type: ignore[arg-type]
            memory_bytes=spec.memory_limit_bytes,
            pids_limit=spec.pids_limit,
            nano_cpus=spec.cpu_quota_cores * 1_000_000_000,
            mounts=mounts,
            init=True,
        )
        if extra_hosts:
            host_config["ExtraHosts"] = extra_hosts

        container_body: dict[str, Any] = {
            "Image": effective_image,
            "Entrypoint": [],
            "Cmd": ["sleep", "infinity"],
            "WorkingDir": working_dir,
            "Tty": False,
            "OpenStdin": False,
            "Env": env_list,
            "Labels": {
                "corsi.run": spec.run_id,
                "corsi.execution": spec.execution_id,
                "corsi.role": spec.role,
            },
            "HostConfig": host_config,
        }
        raw_name = f"corsi-{spec.run_id}-{spec.execution_id}-{uuid.uuid4().hex[:8]}"
        safe_name = _CONTAINER_NAME_RE.sub("-", raw_name)[:63].strip("-")
        created = await self._engine_json("POST", f"/containers/create?name={quote(safe_name)}", container_body)
        container_id = str(created.get("Id", ""))
        if not container_id:
            raise SandboxUnavailableError("Docker container creation did not return an Id")
        await self._engine_json("POST", f"/containers/{quote(container_id, safe='')}/start")

        handle_id = uuid.uuid4().hex
        self._handles[handle_id] = _DockerHandle(
            handle_id=handle_id,
            container_id=container_id,
            spec=spec,
            image=effective_image,
            working_dir=working_dir,
        )
        return handle_id

    def _get_handle(self, handle_id: str) -> _DockerHandle:
        handle = self._handles.get(handle_id)
        if handle is None:
            raise KeyError(f"Unknown sandbox handle: {handle_id!r}")
        return handle

    async def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None:
        handle = self._get_handle(handle_id)
        if inspect.iscoroutinefunction(self.engine.request):
            clean_dest = _validate_dest_dir(dest_dir)
            cid = quote(handle.container_id, safe="")
            await self._engine_request(
                "PUT",
                f"/containers/{cid}/archive?path={quote(clean_dest, safe='/')}",
                tar_stream,
                archive=True,
            )
            return
        await asyncio.to_thread(
            upload_container_archive,
            self.engine,
            handle.container_id,
            tar_stream,
            dest_dir=dest_dir,
        )

    def _emit_exec_event(self, handle: _DockerHandle, result: ExecResult) -> None:
        if self._event_log is None:
            return
        backend_type = "docker_runsc" if handle.spec.isolation_level == "runsc" else "docker_runc"
        run_id = getattr(self._event_log, "run_id", None) or handle.spec.run_id
        self._event_log.add(
            {
                "run_id": run_id,
                "execution_id": handle.spec.execution_id,
                "command_id": result.command_id,
                "kind": "sandbox_exec",
                "ts": time.time(),
                "payload": {
                    "backend_type": backend_type,
                    "exit_code": result.exit_code,
                    "timed_out": result.timed_out,
                    "duration_ms": result.duration_ms,
                },
            }
        )
        self._event_log.flush()

    async def exec(
        self,
        handle_id: str,
        argv: Sequence[str],
        *,
        command_id: str,
        timeout_sec: float,
        no_change_timeout_sec: float | None = None,
    ) -> ExecResult:
        del no_change_timeout_sec  # Docker buffered /exec start waits on command completion.
        handle = self._get_handle(handle_id)
        if not argv:
            raise ValueError("exec argv must not be empty")
        if timeout_sec <= 0:
            raise ValueError("timeout_sec must be positive")
        if any(not isinstance(arg, str) or "\x00" in arg for arg in argv):
            raise ValueError("exec argv entries must be NUL-free strings")

        cid = quote(handle.container_id, safe="")
        started = time.monotonic()
        cmd_argv = list(argv)
        if self._tool_mount is not None:
            cmd_argv = [
                "/bin/sh",
                "-c",
                f'export PATH="{TOOL_MOUNT_PATH_PREFIX}${{PATH:+:$PATH}}"; exec "$@"',
                "--",
                *cmd_argv,
            ]
        exec_cfg = {
            "AttachStdout": True,
            "AttachStderr": True,
            "Tty": False,
            "Cmd": cmd_argv,
            "Env": [f"{k}={v}" for k, v in cpu_quota_env(handle.spec.cpu_quota_cores).items()],
        }
        exec_created = await self._engine_json("POST", f"/containers/{cid}/exec", exec_cfg)
        exec_id = str(exec_created.get("Id", ""))
        if not exec_id:
            raise RuntimeError("Docker exec creation did not return an Id")
        eid = quote(exec_id, safe="")

        try:
            raw_output = await asyncio.wait_for(
                self._engine_request(
                    "POST",
                    f"/exec/{eid}/start",
                    {"Detach": False, "Tty": False},
                    timeout=max(5.0, float(timeout_sec) + 2.0),
                ),
                timeout=timeout_sec,
            )
        except TimeoutError:
            duration_ms = int((time.monotonic() - started) * 1000)
            result = ExecResult(
                command_id=command_id,
                exit_code=124,
                stdout="",
                stderr="Execution timed out",
                duration_ms=duration_ms,
                peak_memory_bytes=self._read_memory(handle.container_id),
                timed_out=True,
            )
            self._emit_exec_event(handle, result)
            return result

        stdout, stderr = _decode_docker_exec_output(raw_output)
        exec_info = await self._engine_json("GET", f"/exec/{eid}/json")
        exit_code = int(exec_info.get("ExitCode", 0))
        duration_ms = int((time.monotonic() - started) * 1000)
        result = ExecResult(
            command_id=command_id,
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            duration_ms=duration_ms,
            peak_memory_bytes=self._read_memory(handle.container_id),
            timed_out=False,
        )
        self._emit_exec_event(handle, result)
        return result

    async def open_stdio(
        self,
        handle_id: str,
        argv: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> StdioStream:
        """Open a live interactive stdio stream inside a running Docker container via docker exec -i."""
        handle = self._get_handle(handle_id)
        if not argv:
            raise ValueError("open_stdio argv must not be empty")
        docker_bin = shutil.which("docker") or "docker"
        cmd: list[str] = [docker_bin, "exec", "-i", "-w", handle.working_dir]
        merged_env = dict(cpu_quota_env(handle.spec.cpu_quota_cores))
        if env:
            # Never clobber container PATH with host-side directories.
            merged_env.update({str(k): str(v) for k, v in env.items() if str(k) != "PATH"})
        # Pass only env var names via -e KEY so secret values never appear in host argv/ps.
        for key in sorted(merged_env):
            cmd.extend(["-e", key])
        cmd.append(handle.container_id)
        pid_file = f"/tmp/.corsi-stdio-{uuid.uuid4().hex[:12]}.pid"
        quoted_argv = " ".join(
            "'" + str(item).replace("'", "'\"'\"'") + "'" for item in argv
        )
        shell_body = f"echo $$ > {pid_file}; exec {quoted_argv}"
        if self._tool_mount is not None:
            shell_body = f"export PATH='{TOOL_MOUNT_PATH_PREFIX}'\"${{PATH:+:$PATH}}\"; {shell_body}"
        cmd.extend(["/bin/sh", "-c", shell_body])
        spawn_env = dict(os.environ)
        spawn_env.update(merged_env)
        stream = await SubprocessStdioStream.spawn(SpawnSpec(command=tuple(cmd), env=spawn_env), inherit_env=False)
        handle.active_streams.append(stream)
        original_close = stream.close

        async def _kill_container_pid() -> None:
            kill_cmd = [
                docker_bin,
                "exec",
                handle.container_id,
                "/bin/sh",
                "-c",
                f"if [ -f {pid_file} ]; then pid=$(cat {pid_file}); rm -f {pid_file}; "
                "kill -TERM \"$pid\" 2>/dev/null || true; "
                "i=0; while kill -0 \"$pid\" 2>/dev/null && [ \"$i\" -lt 5 ]; do sleep 0.05; i=$((i+1)); done; "
                "kill -KILL \"$pid\" 2>/dev/null || true; fi",
            ]
            with contextlib.suppress(OSError, TimeoutError):
                proc = await asyncio.create_subprocess_exec(
                    *kill_cmd,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(proc.wait(), timeout=3.0)

        async def _tracked_close() -> None:
            try:
                await _kill_container_pid()
                await original_close()
            finally:
                if stream in handle.active_streams:
                    handle.active_streams.remove(stream)

        stream.close = _tracked_close  # type: ignore[method-assign]
        return stream

    async def copy_out(
        self, handle_id: str, paths: Sequence[str], *, allow_nested_git: bool = False
    ) -> tuple[bytes, dict]:
        handle = self._get_handle(handle_id)
        if allow_nested_git:
            if handle.working_dir != "/workspace" or tuple(paths) != ("/workspace",):
                raise ValueError("Full workspace export requires /workspace")
            cid = quote(handle.container_id, safe="")
            try:
                raw = await self._engine_request("GET", f"/containers/{cid}/archive?path=/workspace")
            except DockerResponseTooLarge as exc:
                raise CopyOutRejected("Workspace archive exceeds sandbox limit") from exc
            # Ordinary copy-out rewrites names and drops empty directories.
            try:
                clean, metadata = sanitize_copy_out_tar(raw, allowed_prefixes=["workspace"], allow_nested_git=True)
            except ValueError as exc:
                raise CopyOutRejected(str(exc)) from exc
            with tarfile.open(fileobj=io.BytesIO(clean)) as archive:
                root = archive.next()
                if root is None or root.name != "workspace" or not root.isdir():
                    raise CopyOutRejected("Missing Docker workspace root directory")
            return clean, metadata
        if not paths:
            empty_buf = io.BytesIO()
            with tarfile.open(fileobj=empty_buf, mode="w"):
                pass
            return sanitize_copy_out_tar(empty_buf.getvalue())
        cid = quote(handle.container_id, safe="")
        archives: list[bytes] = []
        for path in paths:
            target_path, requested_rel = _resolve_copy_out_target(handle.working_dir, path)
            try:
                raw = await self._engine_request(
                    "GET",
                    f"/containers/{cid}/archive?path={quote(target_path, safe='/')}",
                )
            except DockerError as exc:
                if exc.status == 404:
                    raise SandboxError(f"copy_out path does not exist: {path!r}") from exc
                raise
            archives.append(_rewrite_copy_out_archive(raw, requested_rel, handle.working_dir))
        combined = _merge_tar_archives(archives)
        return sanitize_copy_out_tar(combined)

    async def snapshot(self, handle_id: str) -> str:
        """Commit the running container's filesystem delta into an immutable snapshot image."""
        handle = self._get_handle(handle_id)
        cid = quote(handle.container_id, safe="")
        tag = f"snap-{uuid.uuid4().hex[:16]}"
        snapshot_ref = f"corsi-snap:{tag}"
        body = {
            "Labels": {
                "corsi.managed": "true",
                "corsi.kind": "snapshot",
                "corsi.run": handle.spec.run_id,
                "corsi.execution": handle.spec.execution_id,
            }
        }
        res = await self._engine_json(
            "POST",
            f"/commit?container={cid}&repo=corsi-snap&tag={tag}&pause=true",
            body,
        )
        if not isinstance(res, dict) or not res.get("Id"):
            raise SandboxUnavailableError("Docker commit did not return a snapshot image Id")
        return snapshot_ref

    async def create_offline_from_snapshot(self, snapshot_id: str, spec: SandboxSpec) -> str:
        """Launch a fresh strictly offline container from a committed snapshot image."""
        _validate_snapshot_id(snapshot_id)
        if spec.network_mode != "no-network":
            raise ValueError("Offline snapshot restore requires network_mode='no-network'")
        if spec.egress_endpoint or spec.egress_token or spec.proxy_port is not None:
            raise ValueError("Offline snapshot restore cannot configure egress proxy or credentials")
        offline_spec = replace(
            spec,
            image=snapshot_id,
            network_mode="no-network",
            egress_endpoint=None,
            egress_token=None,
            proxy_port=None,
        )
        return await self.create(offline_spec)

    async def delete_snapshot(self, snapshot_id: str) -> bool:
        """Delete a committed snapshot image; return True if deleted or False if already absent."""
        _validate_snapshot_id(snapshot_id)
        ref = quote(snapshot_id, safe="")
        try:
            await self._engine_request("DELETE", f"/images/{ref}?force=1")
        except DockerError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    async def destroy(self, handle_id: str) -> bool:
        handle = self._handles.get(handle_id)
        if handle is None:
            return False
        for stream in list(handle.active_streams):
            with contextlib.suppress(OSError):
                await stream.close()
        handle.active_streams.clear()
        if inspect.iscoroutinefunction(self.engine.request) or inspect.iscoroutinefunction(self.engine.json):
            cid = quote(handle.container_id, safe="")
            try:
                await self._engine_request("DELETE", f"/containers/{cid}?force=1&v=1")
            except DockerError as exc:
                if exc.status != 404:
                    raise
            try:
                await self._engine_json("GET", f"/containers/{cid}/json")
                absent = False
            except DockerError as exc:
                if exc.status != 404:
                    raise
                absent = True
        else:
            absent = await asyncio.to_thread(
                delete_docker_resource_and_confirm,
                self.engine,
                handle.container_id,
                kind="containers",
            )
        if absent:
            self._handles.pop(handle_id, None)
            return True
        return False
