# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Canonical sandbox exception hierarchy shared across control, backends, and clients."""

from __future__ import annotations


class SandboxError(RuntimeError):
    """Base failure raised by sandbox lifecycle, transport, and ledger invariants."""


class SandboxUnavailableError(SandboxError):
    """Raised when the requested isolation backend or runtime is unavailable (fail-closed)."""
