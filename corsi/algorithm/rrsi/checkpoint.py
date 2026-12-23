# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RRSI incumbent state and the decision records that place each attempt in a round."""

import json
import re

from corsi.kernel.checkpoint.algorithm import (
    BaseCheckpoint,
    decode_state,
    encode_state,
    history_snapshots,
    require_version,
)
from corsi.kernel.checkpoint.contracts import ImportPlan, IncompatibleCheckpoint, SavedState
from corsi.substrate.storage._archive_storage import read_regular


class RrsiCheckpoint(BaseCheckpoint):
    method = "rrsi"
    attach_without_nodes = True

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        snapshots = [state["current"], state["best_version"], *state["versions"]]
        snapshots.extend(history_snapshots(state.get("history", ())))
        calibration = state.get("calibration") or {}
        evaluations = [state["report"], *calibration.get("evaluation_ids", ())]
        return SavedState(encode_state(state), tuple(snapshots), tuple(evaluations))

    def load(self, payload, version):
        require_version(version, self.state_version)
        return decode_state(payload)

    @staticmethod
    def plan_import(state, context):
        if context.scoring_context_changed:
            raise IncompatibleCheckpoint(
                "rrsi checkpoint includes scoring-dependent state. "
                "Choose a candidate point to change evaluation conditions."
            )
        return ImportPlan()

    @staticmethod
    def decision_rounds(archive):
        rounds = {}
        for row in archive.query(kind="runtime_recorded"):
            event = row["event"]
            if re.fullmatch(r"rrsi:round-\d+:decision", event["metadata"].get("key", "")):
                decision = json.loads(read_regular(archive.directory, event["artifacts"][0]["path"]))
                for outcome in decision["outcomes"]:
                    rounds[outcome["attempt_id"]] = decision["round"] + 1
        return rounds

    @staticmethod
    def round_number(node, match, decisions):
        number = node.get("round")
        if number is None:
            return decisions.get(node["node_id"])
        return number

    @staticmethod
    def display(state):
        return dict(population=state.get("versions"), current_version=state.get("current"))


CHECKPOINT = RrsiCheckpoint()
