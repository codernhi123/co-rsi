# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Harness^2 checkpoint persistence for per-domain improvement library R_t and validation history."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from corsi.algorithm.harness2.library_store import all_state_snapshots
from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


class Harness2Checkpoint(BaseCheckpoint):
    method = "harness2"

    @staticmethod
    def dump(state: Mapping[str, Any], *, index: int = 0, baseline: str = "baseline") -> SavedState:
        del index, baseline
        snapshots = all_state_snapshots(state)
        eval_ids = [ref for ref in (state.get("eval_ids") or ()) if isinstance(ref, str) and ref]
        return SavedState(
            encode_state(state),
            tuple(dict.fromkeys(snapshots)),
            tuple(dict.fromkeys(eval_ids)),
        )

    def load(self, payload: Any, version: int) -> Any:
        require_version(version, self.state_version)
        return decode_state(payload)

    def plan_import(self, state: Any, context: Any) -> ImportPlan:
        del state
        source_mode = ((context.source_config or {}).get("orchestrator") or {}).get("config", {}).get("mode", "offline")
        target_mode = ((context.target_config or {}).get("orchestrator") or {}).get("config", {}).get("mode", "offline")
        if target_mode != source_mode:
            raise IncompatibleCheckpoint(
                "harness2 online and offline checkpoint state differ. Select a candidate to change mode."
            )
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                f"{self.method} checkpoint includes scoring-dependent validation/online telemetry state. "
                "Choose a candidate point to change evaluation conditions."
            )
        return ImportPlan()

    @staticmethod
    def display(state: Mapping[str, Any]) -> dict[str, Any]:
        snaps = all_state_snapshots(state)
        is_online = state.get("mode") == "online" or (
            state.get("mode") is None
            and state.get("best_val_eval_id") is None
            and state.get("best_val_score") is None
        )
        if is_online:
            current = (
                state.get("consolidated_snapshot_id")
                or state.get("last_adopted_snapshot_id")
                or state.get("root_snapshot_id")
            )
        else:
            current = (
                state.get("best_snapshot_id")
                or state.get("consolidated_snapshot_id")
                or state.get("last_adopted_snapshot_id")
                or state.get("root_snapshot_id")
            )
        return dict(population=snaps, current_version=current)


CHECKPOINT = Harness2Checkpoint()
