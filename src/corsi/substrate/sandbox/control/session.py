# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared ContextVar session holding long-lived SandboxRunner, ExecutionLedger, and EgressVaultServer."""

from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any

from corsi.substrate.sandbox.backends.protocol import SandboxBackend
from corsi.substrate.sandbox.egress.metering import LeaseProvider

from .admission import AdmissionController
from .ledger import LedgerStore
from .runner import SandboxRunner


@dataclass
class ManagedSandboxSession:
    """Active long-lived sandbox session shared across multiple managed executions."""

    backend_name: str
    backend: SandboxBackend
    ledger: LedgerStore
    vault: LeaseProvider | None
    runner: SandboxRunner
    config: Any = None
    admission: AdmissionController | None = None


_ACTIVE_SESSION: ContextVar[ManagedSandboxSession | None] = ContextVar(
    "corsi_managed_sandbox_session",
    default=None,
)


def active_sandbox_session() -> ManagedSandboxSession | None:
    """Return the currently active ManagedSandboxSession, if any."""
    return _ACTIVE_SESSION.get()


def set_active_sandbox_session(session: ManagedSandboxSession) -> Token[ManagedSandboxSession | None]:
    """Activate a ManagedSandboxSession for the current context."""
    return _ACTIVE_SESSION.set(session)


def reset_active_sandbox_session(token: Token[ManagedSandboxSession | None]) -> None:
    """Restore the previous ManagedSandboxSession context."""
    _ACTIVE_SESSION.reset(token)
