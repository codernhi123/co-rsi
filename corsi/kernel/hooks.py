# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Internal (op_kind, slot) governance hooks without leaking Stage enums externally."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

OpKind = Literal["compute", "edit", "rollout", "evaluate", "retain"]


@dataclass(frozen=True)
class GovernanceHooks:
    """Resolve slot-scoped timeouts, metering attribution and telemetry tags."""

    default_timeout: float = 60.0
    slot_timeouts: Mapping[str, float] = field(default_factory=dict)

    def resolve_timeout(
        self,
        op_kind: OpKind,
        slot: str | None = None,
        *,
        default_timeout: float | None = None,
    ) -> float:
        """Look up timeout override by slot name before falling back to role/op_kind/default."""
        if slot and slot in self.slot_timeouts:
            return float(self.slot_timeouts.get(slot, self.default_timeout))
        if slot and slot.startswith("filter_") and "filter" in self.slot_timeouts:
            return float(self.slot_timeouts.get("filter", self.default_timeout))
        if op_kind in self.slot_timeouts:
            return float(self.slot_timeouts.get(op_kind, self.default_timeout))
        if default_timeout is not None:
            return float(default_timeout)
        return float(self.default_timeout)

    @staticmethod
    def attribution(op_kind: OpKind, slot: str | None = None) -> dict[str, str]:
        """Return internal metering/audit attribution tags for an orthogonal call."""
        return {"op_kind": op_kind, "slot": slot or op_kind}

    @staticmethod
    def emit_event(
        events: Any,
        *,
        op_kind: OpKind,
        slot: str | None,
        key: str,
        status: str,
        duration_ms: float,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """Record one lightweight observation event if an event sink is active."""
        if events is None or not hasattr(events, "append_observation"):
            return
        payload: dict[str, Any] = {
            "kind": "primitive_call",
            "call_id": key,
            "status": status,
            "metadata": {
                "op_kind": op_kind,
                "slot": slot or op_kind,
                "duration_ms": round(float(duration_ms), 3),
                **(dict(extra) if extra else {}),
            },
        }
        try:
            events.append_observation(payload)
        except Exception:
            # Telemetry emission must never abort committed evolution state.
            return
