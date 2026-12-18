# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Lease, metering receipt, and protocol-agnostic LLM token extraction."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

from .guard import SecretBinding


@dataclass(frozen=True)
class EgressLease:
    """Scoped, revocable egress capability issued to one sandbox execution."""

    lease_token: str
    run_id: str
    execution_id: str
    allowed_domains: tuple[str, ...] = ()
    secret_bindings: tuple[SecretBinding, ...] = ()
    max_calls: int = 11
    role_budgets: Mapping[str, int] = field(default_factory=dict)
    allow_loopback_upstream: bool = False
    wire_api: Literal["chat", "responses", "messages", "http"] = "chat"
    upstream_base_url: str | None = None
    upstream_api_key: str | None = None
    upstream_model: str | None = None
    deadline_at: float | None = None


@dataclass(frozen=True)
class MeteringReceipt:
    """Authoritative billing and security audit receipt for one leased execution."""

    run_id: str
    execution_id: str
    physical_calls: int
    usage_tokens: dict[str, int]
    budget_rejections: dict[str, int]
    security_violations: tuple[str, ...]
    audit_complete: bool
    unknown_usage: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt to JSON-friendly dictionary."""
        return {
            "run_id": self.run_id,
            "execution_id": self.execution_id,
            "physical_calls": self.physical_calls,
            "usage_tokens": dict(self.usage_tokens),
            "budget_rejections": dict(self.budget_rejections),
            "security_violations": list(self.security_violations),
            "audit_complete": self.audit_complete,
            "unknown_usage": self.unknown_usage,
        }


@runtime_checkable
class LeaseProvider(Protocol):
    """Plug-in control-plane protocol for host or cluster egress vault services."""

    def issue_lease(
        self,
        *,
        run_id: str,
        execution_id: str,
        allowed_domains: Sequence[str] = (),
        secret_bindings: Sequence[SecretBinding] = (),
        max_calls: int = 11,
        role_budgets: Mapping[str, int] | None = None,
        allow_loopback_upstream: bool = False,
        wire_api: Literal["chat", "responses", "messages", "http"] = "chat",
        upstream_base_url: str | None = None,
        upstream_api_key: str | None = None,
        upstream_model: str | None = None,
        deadline_at: float | None = None,
    ) -> EgressLease:
        ...

    def revoke_lease(self, lease_token: str) -> MeteringReceipt:
        ...

    def endpoint_for_reachability(self, reachability: str) -> str:
        ...


def _safe_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _extract_usage_dict(usage: Any) -> dict[str, int]:
    if not isinstance(usage, Mapping):
        return {}
    prompt = _safe_int(usage.get("prompt_tokens"))
    if prompt is None:
        prompt = _safe_int(usage.get("input_tokens"))
    completion = _safe_int(usage.get("completion_tokens"))
    if completion is None:
        completion = _safe_int(usage.get("output_tokens"))
    total = _safe_int(usage.get("total_tokens"))
    if total is None and prompt is not None and completion is not None:
        total = prompt + completion
    result: dict[str, int] = {}
    if prompt is not None:
        result["input_tokens"] = prompt
    if completion is not None:
        result["output_tokens"] = completion
    if total is not None:
        result["total_tokens"] = total
    return result


def extract_usage_from_json(payload: Mapping[str, Any]) -> tuple[dict[str, int], bool]:
    """Extract normalized token counts from a Chat, Responses, or Messages JSON payload."""
    usage = payload.get("usage")
    if usage is None and isinstance(payload.get("response"), Mapping):
        usage = payload["response"].get("usage")
    parsed = _extract_usage_dict(usage)
    if not parsed:
        return {}, False
    return parsed, True


def extract_usage_from_sse(raw_bytes: bytes) -> tuple[dict[str, int], bool]:
    """Extract terminal token usage from SSE chunks (Chat, Responses, or Messages)."""
    text = raw_bytes.decode("utf-8", errors="replace")
    merged: dict[str, int] = {}
    saw_done = False
    saw_terminal_event = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        body = stripped[5:].strip()
        if not body:
            continue
        if body == "[DONE]":
            saw_done = True
            continue
        try:
            event = json.loads(body)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        event_type = event.get("type")
        if event_type in ("response.completed", "message_stop"):
            saw_terminal_event = True
        if isinstance(event.get("usage"), Mapping):
            merged.update(_extract_usage_dict(event["usage"]))
        elif isinstance(event.get("response"), Mapping) and isinstance(event["response"].get("usage"), Mapping):
            merged.update(_extract_usage_dict(event["response"]["usage"]))
        elif isinstance(event.get("message"), Mapping) and isinstance(event["message"].get("usage"), Mapping):
            merged.update(_extract_usage_dict(event["message"]["usage"]))
        choices = event.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if isinstance(choice, Mapping) and choice.get("finish_reason") is not None:
                    saw_terminal_event = True
    if "total_tokens" not in merged and "input_tokens" in merged and "output_tokens" in merged:
        merged["total_tokens"] = merged["input_tokens"] + merged["output_tokens"]
    complete = bool(merged) and (saw_done or saw_terminal_event or "output_tokens" in merged)
    return merged, complete
