# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Clean sandbox control plane: SQLite ledger, bounded mailbox, shared session, and runner."""

from .admission import (
    ADMISSION_ENTRY_POINT_GROUP,
    AdmissionController,
    AdmissionRegistry,
    LocalDirectAdmission,
    PlacementTicket,
    create_admission,
    get_admission_registry,
    register_admission,
    registered_admissions,
    resolve_ticket_backend,
)
from .ledger import ExecutionLedger, LedgerStore
from .mailbox import MAX_REQUEST_BYTES, MAX_RESPONSE_BYTES, HostMailbox, MailboxMessage
from .runner import AgentRuntimeSpec, SandboxRunner, SandboxRunOutcome, SandboxRunRequest
from .session import (
    ManagedSandboxSession,
    active_sandbox_session,
    reset_active_sandbox_session,
    set_active_sandbox_session,
)

__all__ = [
    "ADMISSION_ENTRY_POINT_GROUP",
    "MAX_REQUEST_BYTES",
    "MAX_RESPONSE_BYTES",
    "AdmissionController",
    "AdmissionRegistry",
    "AgentRuntimeSpec",
    "ExecutionLedger",
    "HostMailbox",
    "LedgerStore",
    "LocalDirectAdmission",
    "MailboxMessage",
    "ManagedSandboxSession",
    "PlacementTicket",
    "SandboxRunOutcome",
    "SandboxRunRequest",
    "SandboxRunner",
    "active_sandbox_session",
    "create_admission",
    "get_admission_registry",
    "register_admission",
    "registered_admissions",
    "reset_active_sandbox_session",
    "resolve_ticket_backend",
    "set_active_sandbox_session",
]
