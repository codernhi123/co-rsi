# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""DarwinX keeps the natural-selection archive snapshots and recorded evaluation IDs."""

from corsi.kernel.checkpoint.algorithm import BaseCheckpoint, decode_state, encode_state, require_version
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState


def _archive_snapshots(state) -> list[str]:
    archive = state.get("archive") or {}
    snapshots: list[str] = []
    if isinstance(archive, dict):
        nodes = archive.get("nodes") or ()
        iterable = nodes.values() if isinstance(nodes, dict) else nodes
        for node in iterable:
            if isinstance(node, dict) and node.get("snapshot_id"):
                snapshots.append(node["snapshot_id"])
    return list(dict.fromkeys(snapshots))


class DarwinXCheckpoint(BaseCheckpoint):
    method = "darwinx"

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots = _archive_snapshots(state)
        evaluations = [ref for ref in state.get("eval_ids", ()) if ref is not None]
        return SavedState(encode_state(state), tuple(snapshots), tuple(dict.fromkeys(evaluations)))

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    def plan_import(self, state, context):
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                f"{self.method} checkpoint includes scoring-dependent state. "
                "Choose a candidate point to change evaluation conditions."
            )
        return ImportPlan()

    @staticmethod
    def display(state):
        population = _archive_snapshots(state)
        return dict(population=population, current_version=population[-1] if population else None)


CHECKPOINT = DarwinXCheckpoint()
