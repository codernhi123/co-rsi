# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Canonical sandbox exception hierarchy shared across control, backends, and clients."""

from __future__ import annotations

from typing import Any


class SandboxError(RuntimeError):
    """Base failure raised by sandbox lifecycle, transport, and ledger invariants."""


class SandboxUnavailableError(SandboxError):
    """Raised when the requested isolation backend or runtime is unavailable (fail-closed)."""


class SandboxHandoffError(SandboxError):
    """Raised when Stage A artifact or snapshot handoff fails after candidate execution."""

    def __init__(
        self,
        message: str,
        *,
        handoff_mode: str,
        token_usage: dict[str, Any] | None = None,
        metering_receipt: Any = None,
        exec_result: Any = None,
        cleanup_confirmed: bool = False,
        retryable: bool = False,
        backend_type: str = "",
        node_id: str | None = None,
        ticket_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.handoff_mode = handoff_mode
        self.token_usage = token_usage
        self.metering_receipt = metering_receipt
        self.exec_result = exec_result
        self.cleanup_confirmed = cleanup_confirmed
        self.retryable = retryable
        self.backend_type = backend_type
        self.node_id = node_id
        self.ticket_id = ticket_id
