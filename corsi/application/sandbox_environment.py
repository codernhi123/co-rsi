# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Declarative sandbox configuration resolver and shared managed session lifecycle."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from corsi.substrate.sandbox.backends.protocol import IsolationLevel, MountSpec, NetworkMode, SandboxBackend
from corsi.substrate.sandbox.backends.registry import create_backend, isolation_level_for_backend
from corsi.substrate.sandbox.control.admission import AdmissionController, LocalDirectAdmission, create_admission
from corsi.substrate.sandbox.control.ledger import ExecutionLedger, LedgerStore
from corsi.substrate.sandbox.control.mailbox import HostMailbox
from corsi.substrate.sandbox.control.runner import SandboxRunner
from corsi.substrate.sandbox.control.session import (
    ManagedSandboxSession,
    active_sandbox_session,
    reset_active_sandbox_session,
    set_active_sandbox_session,
)
from corsi.substrate.sandbox.egress.metering import LeaseProvider
from corsi.substrate.sandbox.egress.vault import EgressVaultServer

ImagePolicy = Literal["standard", "audited"]


@dataclass(frozen=True)
class SandboxEnvironmentConfig:
    """Validated user-facing sandbox configuration."""

    backend: str = "os_light"
    runtime: Literal["runc", "runsc", "os_light", "microvm"] | None = None
    isolation_level: IsolationLevel = "os_light"
    network: NetworkMode = "egress-gateway"
    image_policy: ImagePolicy = "standard"
    allow_loopback_model: bool = False
    dev_mount_source: bool = False
    source_root: str | None = None
    options: Mapping[str, Any] = field(default_factory=dict)
    vault_bind_host: str | None = None
    vault_advertised_endpoint: str | None = None
    admission: str = "local"
    admission_options: Mapping[str, Any] = field(default_factory=dict)

    def dev_mounts(self, target_dir: str = "/project") -> tuple[MountSpec, ...]:
        """Build read-only source mounts when dev_mount_source=True."""
        if not self.dev_mount_source or not self.source_root:
            return ()
        resolved = Path(self.source_root).resolve()
        if not resolved.is_dir():
            raise ValueError(f"Sandbox dev_mount_source root does not exist: {self.source_root!r}")
        return (MountSpec(source=str(resolved), target=target_dir, read_only=True, kind="bind"),)


def resolve_sandbox_environment(
    raw_config: Mapping[str, Any] | None,
    *,
    source_root: str | Path | None = None,
) -> SandboxEnvironmentConfig:
    """Parse and fail-closed validate declarative `sandbox:` configuration."""
    cfg = dict(raw_config or {})
    allowed_keys = {
        "backend",
        "runtime",
        "isolation_level",
        "network",
        "image_policy",
        "allow_loopback_model",
        "dev_mount_source",
        "options",
        "vault_bind_host",
        "vault_advertised_endpoint",
        "admission",
        "admission_options",
    }
    unknown = set(cfg) - allowed_keys
    if unknown:
        raise ValueError(f"Unknown sandbox configuration keys: {sorted(unknown)}")

    backend = str(cfg.get("backend", "os_light")).strip()
    if not backend:
        raise ValueError("sandbox.backend must be a non-empty string")

    raw_runtime = cfg.get("runtime")
    runtime: Literal["runc", "runsc", "os_light", "microvm"] | None = None
    if raw_runtime is not None:
        if raw_runtime not in ("os_light", "runc", "runsc", "microvm"):
            raise ValueError(
                f"sandbox.runtime must be one of ('os_light', 'runc', 'runsc', 'microvm'), got {raw_runtime!r}"
            )
        runtime = raw_runtime

    raw_level = cfg.get("isolation_level")
    explicit_level: str | None = None
    if raw_level is not None:
        if raw_level not in ("os_light", "runc", "runsc", "microvm"):
            raise ValueError(f"sandbox.isolation_level invalid: {raw_level!r}")
        explicit_level = str(raw_level)

    isolation_level = isolation_level_for_backend(backend, runtime=runtime, isolation_level=explicit_level)

    raw_options = cfg.get("options")
    parsed_options: dict[str, Any] = {}
    if raw_options is not None:
        if not isinstance(raw_options, Mapping):
            raise ValueError("sandbox.options must be a mapping")
        parsed_options = dict(raw_options)

    raw_bind_host = cfg.get("vault_bind_host")
    vault_bind_host: str | None = None
    if raw_bind_host is not None:
        if not isinstance(raw_bind_host, str) or not raw_bind_host.strip():
            raise ValueError("sandbox.vault_bind_host must be a non-empty string")
        vault_bind_host = raw_bind_host.strip()

    raw_adv_endpoint = cfg.get("vault_advertised_endpoint")
    vault_advertised_endpoint: str | None = None
    if raw_adv_endpoint is not None:
        if not isinstance(raw_adv_endpoint, str) or not raw_adv_endpoint.strip():
            raise ValueError("sandbox.vault_advertised_endpoint must be an http(s) URL")
        cleaned_adv = raw_adv_endpoint.strip().rstrip("/")
        parsed_adv = urlsplit(cleaned_adv)
        if parsed_adv.scheme not in ("http", "https") or not parsed_adv.hostname:
            raise ValueError("sandbox.vault_advertised_endpoint must be a valid http(s) URL")
        if parsed_adv.username is not None or parsed_adv.password is not None:
            raise ValueError("sandbox.vault_advertised_endpoint must not embed credentials")
        vault_advertised_endpoint = cleaned_adv

    network = cfg.get("network", "egress-gateway")
    if network not in ("no-network", "egress-gateway"):
        raise ValueError(f"sandbox.network must be 'no-network' or 'egress-gateway', got {network!r}")

    image_policy = cfg.get("image_policy", "standard")
    if image_policy not in ("standard", "audited"):
        raise ValueError(f"sandbox.image_policy must be 'standard' or 'audited', got {image_policy!r}")

    allow_loopback = cfg.get("allow_loopback_model", False)
    if not isinstance(allow_loopback, bool):
        raise ValueError("sandbox.allow_loopback_model must be a boolean")

    dev_mount_source = cfg.get("dev_mount_source", False)
    if not isinstance(dev_mount_source, bool):
        raise ValueError("sandbox.dev_mount_source must be a boolean")

    if image_policy == "audited" and (allow_loopback or dev_mount_source):
        raise ValueError("image_policy='audited' forbids dev fast-lane flags (allow_loopback_model / dev_mount_source)")

    admission_name = str(cfg.get("admission", "local")).strip()
    if not admission_name:
        raise ValueError("sandbox.admission must be a non-empty string")
    raw_adm_opts = cfg.get("admission_options")
    parsed_adm_opts: dict[str, Any] = {}
    if raw_adm_opts is not None:
        if not isinstance(raw_adm_opts, Mapping):
            raise ValueError("sandbox.admission_options must be a mapping")
        parsed_adm_opts = dict(raw_adm_opts)

    return SandboxEnvironmentConfig(
        backend=backend,
        runtime=runtime,
        isolation_level=isolation_level,
        network=network,
        image_policy=image_policy,
        allow_loopback_model=allow_loopback,
        dev_mount_source=dev_mount_source,
        source_root=str(source_root) if source_root is not None else None,
        options=parsed_options,
        vault_bind_host=vault_bind_host,
        vault_advertised_endpoint=vault_advertised_endpoint,
        admission=admission_name,
        admission_options=parsed_adm_opts,
    )


@contextmanager
def managed_sandbox_session(
    config: SandboxEnvironmentConfig,
    *,
    ledger_path: str | Path,
    backend: SandboxBackend | None = None,
    backend_options: Mapping[str, Any] | None = None,
    vault_host: str | None = None,
    event_log: Any = None,
    mailbox: HostMailbox | None = None,
    admission: AdmissionController | None = None,
    ledger: LedgerStore | None = None,
    vault: LeaseProvider | None = None,
) -> Iterator[ManagedSandboxSession]:
    """Run one shared LedgerStore + LeaseProvider + AdmissionController + SandboxRunner session."""
    options = dict(config.options)
    if backend_options:
        options.update(backend_options)
    if config.backend == "docker" and "default_level" not in options:
        options["default_level"] = config.isolation_level
    resolved_backend = backend or create_backend(config.backend, **options)
    resolved_admission = admission or create_admission(config.admission, **dict(config.admission_options))

    owns_ledger = ledger is None
    resolved_ledger: LedgerStore = ledger if ledger is not None else ExecutionLedger(ledger_path)

    owns_vault = False
    resolved_vault: LeaseProvider | None = vault
    local_vault: EgressVaultServer | None = None
    if config.network == "egress-gateway" and resolved_vault is None:
        reachability = resolved_backend.capabilities().effective_vault_reachability
        may_route_remotely = config.admission != "local" or not isinstance(
            resolved_admission, LocalDirectAdmission
        )
        default_bind = (
            "0.0.0.0"
            if may_route_remotely or reachability in ("container_bridge", "external")
            else "127.0.0.1"
        )
        bind_host = vault_host if vault_host is not None else (config.vault_bind_host or default_bind)
        local_vault = EgressVaultServer(
            host=bind_host,
            advertised_endpoint=config.vault_advertised_endpoint,
            event_log=event_log,
        )
        local_vault.start()
        resolved_vault = local_vault
        owns_vault = True

    runner = SandboxRunner(
        resolved_backend,
        resolved_ledger,
        vault=resolved_vault,
        mailbox=mailbox,
        admission=resolved_admission,
    )
    session = ManagedSandboxSession(
        backend_name=config.backend,
        backend=resolved_backend,
        ledger=resolved_ledger,
        vault=resolved_vault,
        runner=runner,
        config=config,
        admission=resolved_admission,
    )
    token = set_active_sandbox_session(session)
    try:
        yield session
    finally:
        reset_active_sandbox_session(token)
        if owns_vault and local_vault is not None:
            local_vault.stop()
        if owns_ledger:
            resolved_ledger.close()


__all__ = [
    "ImagePolicy",
    "ManagedSandboxSession",
    "SandboxEnvironmentConfig",
    "active_sandbox_session",
    "managed_sandbox_session",
    "resolve_sandbox_environment",
]
