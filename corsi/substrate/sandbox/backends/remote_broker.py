# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SandboxBackend adapter wrapping a remote audited Broker service."""

from __future__ import annotations

import asyncio
import base64
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from corsi.substrate.sandbox.client import BrokerClient, SandboxError, client_from_environment
from corsi.substrate.sandbox.payload import extract_tar_to_bytes_map, pack_relative_tar, sanitize_copy_out_tar

from .protocol import (
    BackendCapabilities,
    ExecResult,
    IsolationLevel,
    SandboxSpec,
    SandboxUnavailableError,
)


@dataclass
class _RemoteHandle:
    handle_id: str
    spec: SandboxSpec
    files: dict[str, str]
    gateway_ref: str
    result_paths: tuple[str, ...] = ()


class RemoteBrokerBackend:
    """Plug-in SandboxBackend delegating isolated container execution to a remote Broker."""

    def __init__(
        self,
        client: BrokerClient | None = None,
        *,
        default_image: str = "corsi-liteagent:latest",
        gateway_ref: str = "default",
    ) -> None:
        self._client = client
        self._default_image = default_image
        self._gateway_ref = gateway_ref
        self._handles: dict[str, _RemoteHandle] = {}

    def _get_client(self) -> BrokerClient:
        if self._client is not None:
            return self._client
        try:
            return client_from_environment()
        except (KeyError, OSError, ValueError) as exc:
            raise SandboxUnavailableError(f"Remote Broker configuration unavailable: {exc}") from exc

    async def preflight(self, required_level: IsolationLevel) -> None:
        if required_level not in ("runc", "runsc"):
            raise SandboxUnavailableError(
                f"RemoteBrokerBackend only supports 'runc' or 'runsc', got {required_level!r}"
            )
        client = self._get_client()
        try:
            await asyncio.to_thread(client.health)
        except (SandboxError, OSError, ValueError) as exc:
            raise SandboxUnavailableError(f"Remote Broker health check failed: {exc}") from exc

    @staticmethod
    def capabilities() -> BackendCapabilities:
        return BackendCapabilities(
            backend_type="remote_broker",
            isolation_level="runc",
            supports_offline_nic_removal=True,
            supports_cgroup_v2_memory_current=False,
            supports_snapshot_resume=False,
            supports_enforced_egress_gateway=True,
            supports_host_bind_mounts=False,
            vault_reachability="external",
        )

    async def create(self, spec: SandboxSpec) -> str:
        if spec.isolation_level not in ("runc", "runsc"):
            raise SandboxUnavailableError(
                f"RemoteBrokerBackend does not support isolation_level={spec.isolation_level!r}"
            )
        handle_id = uuid.uuid4().hex
        self._handles[handle_id] = _RemoteHandle(
            handle_id=handle_id,
            spec=spec,
            files={},
            gateway_ref=self._gateway_ref,
            result_paths=tuple(spec.result_paths),
        )
        return handle_id

    async def copy_in(self, handle_id: str, tar_stream: bytes, dest_dir: str) -> None:
        del dest_dir
        handle = self._handles.get(handle_id)
        if handle is None:
            raise KeyError(f"Unknown remote sandbox handle: {handle_id!r}")
        for rel_path, data in extract_tar_to_bytes_map(tar_stream).items():
            handle.files[rel_path] = base64.b64encode(data).decode("ascii")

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
        handle = self._handles.get(handle_id)
        if handle is None:
            raise KeyError(f"Unknown remote sandbox handle: {handle_id!r}")
        client = self._get_client()
        spec = handle.spec
        scope = {"run_id": spec.run_id, "execution_id": spec.execution_id}
        deadline = time.time() + float(timeout_sec)
        request: dict[str, Any] = {
            "run_id": spec.run_id,
            "execution_id": spec.execution_id,
            "task_id": f"{spec.run_id}:{spec.execution_id}",
            "profile": "container",
            "deadline": deadline,
            "image": spec.image or self._default_image,
            "argv": list(argv),
            "files": dict(handle.files),
            "result_paths": list(handle.result_paths),
            "gateway_ref": handle.gateway_ref,
            "runtime": spec.isolation_level,
        }
        if spec.network_mode == "no-network":
            request["sandbox_hook"] = True
        started = time.monotonic()

        def _run_remote() -> dict[str, Any]:
            client.call("create", request)
            client.call("start", scope)
            while True:
                outcome = client.call("wait", scope)
                if "result" in outcome:
                    return outcome
                if time.time() >= deadline:
                    return {"result": {"exit_code": 124, "stdout": "", "stderr": "", "timed_out": True, "files": {}}}
                time.sleep(0.1)

        outcome = await asyncio.to_thread(_run_remote)
        res = outcome.get("result") or {}
        raw_files = res.get("files") or {}
        for path, b64 in raw_files.items():
            handle.files[path] = b64
        stdout_b = base64.b64decode(res.get("stdout", "")) if res.get("stdout") else b""
        stderr_b = base64.b64decode(res.get("stderr", "")) if res.get("stderr") else b""
        return ExecResult(
            command_id=command_id,
            exit_code=int(res.get("exit_code", 1)),
            stdout=stdout_b.decode("utf-8", errors="replace"),
            stderr=stderr_b.decode("utf-8", errors="replace"),
            duration_ms=int((time.monotonic() - started) * 1000),
            peak_memory_bytes=None,
            timed_out=bool(res.get("timed_out", False)),
        )

    async def copy_out(
        self, handle_id: str, paths: Sequence[str], *, allow_nested_git: bool = False
    ) -> tuple[bytes, dict]:
        if allow_nested_git:
            raise NotImplementedError("Full workspace export requires a snapshot backend")
        handle = self._handles.get(handle_id)
        if handle is None:
            raise KeyError(f"Unknown remote sandbox handle: {handle_id!r}")
        selected: dict[str, bytes] = {}
        for path in paths:
            b64 = handle.files.get(path)
            if b64 is not None:
                selected[path] = base64.b64decode(b64)
        tar_bytes = pack_relative_tar(selected)
        return sanitize_copy_out_tar(tar_bytes)

    async def destroy(self, handle_id: str) -> bool:
        handle = self._handles.get(handle_id)
        if handle is None:
            return False
        client = self._get_client()
        scope = {"run_id": handle.spec.run_id, "execution_id": handle.spec.execution_id}
        cleanup = await asyncio.to_thread(client.call, "delete", scope)
        confirmed = bool(cleanup.get("cleanup_confirmed"))
        if confirmed:
            self._handles.pop(handle_id, None)
        return confirmed
