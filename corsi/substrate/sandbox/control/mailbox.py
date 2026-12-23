# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Agent-agnostic bounded host IPC mailbox replacing hardcoded worker_history checks."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

MAX_REQUEST_BYTES = 16 * 1024
MAX_RESPONSE_BYTES = 128 * 1024


@dataclass(frozen=True)
class MailboxMessage:
    """Published immutable host response for one bounded sequence number."""

    sequence: int
    request_payload: bytes
    response_payload: bytes


class HostMailbox:
    """Bounded, sequence-ordered, idempotent host IPC channel for any declared sandbox execution."""

    def __init__(self, handler: Callable[[bytes], bytes] | None = None) -> None:
        self._handler = handler
        self._lock = threading.RLock()
        self._channels: dict[tuple[str, str], dict[int, MailboxMessage]] = {}
        self._next_seq: dict[tuple[str, str], int] = {}

    def exchange(
        self,
        run_id: str,
        execution_id: str,
        sequence: int,
        request_payload: bytes | dict[str, Any],
        *,
        handler: Callable[[bytes], bytes] | None = None,
    ) -> bytes:
        """Process or idempotently replay a bounded host-side query for an active execution."""
        if type(sequence) is not int or sequence < 1:
            raise ValueError("Mailbox sequence must be a positive integer")
        raw_req = (
            request_payload
            if isinstance(request_payload, bytes)
            else json.dumps(request_payload, sort_keys=True).encode("utf-8")
        )
        if len(raw_req) > MAX_REQUEST_BYTES:
            raise ValueError(f"Mailbox request exceeds {MAX_REQUEST_BYTES} bytes")

        key = (run_id, execution_id)
        with self._lock:
            channel = self._channels.setdefault(key, {})
            existing = channel.get(sequence)
            if existing is not None:
                if existing.request_payload != raw_req:
                    raise ValueError(f"Conflicting mailbox payload for sequence {sequence}")
                return existing.response_payload
            expected = self._next_seq.get(key, 1)
            if sequence != expected:
                raise ValueError(f"Expected mailbox sequence {expected}, got {sequence}")

        fn = handler or self._handler
        if fn is None:
            raise RuntimeError("No HostMailbox handler configured")
        raw_resp = fn(raw_req)
        if not isinstance(raw_resp, bytes):
            raw_resp = json.dumps(raw_resp, sort_keys=True).encode("utf-8")
        if len(raw_resp) > MAX_RESPONSE_BYTES:
            raise ValueError(f"Mailbox response exceeds {MAX_RESPONSE_BYTES} bytes")

        with self._lock:
            channel = self._channels.setdefault(key, {})
            existing = channel.get(sequence)
            if existing is not None:
                return existing.response_payload
            channel[sequence] = MailboxMessage(
                sequence=sequence,
                request_payload=raw_req,
                response_payload=raw_resp,
            )
            self._next_seq[key] = sequence + 1
            return raw_resp

    def release(self, run_id: str, execution_id: str) -> None:
        with self._lock:
            key = (run_id, execution_id)
            self._channels.pop(key, None)
            self._next_seq.pop(key, None)
