# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared persistence helpers for algorithm-owned checkpoint state."""

from corsi.contracts.models import AttemptStatus, AttemptSummary, Stage
from corsi.kernel.checkpoint.contracts import ImportPlan, SavedState, UnsupportedStateVersion

_HISTORY_KEYS = frozenset({"attempt_id", "parent_id", "candidate_id", "status", "reason", "failed_stage"})
_HISTORY_REQUIRED = frozenset({"attempt_id", "parent_id", "candidate_id", "status", "reason"})


def encode_state(value):
    """Convert runtime objects into stable JSON fields. List order is preserved."""
    if isinstance(value, AttemptSummary):
        return {
            "attempt_id": value.attempt_id,
            "parent_id": value.parent_id,
            "candidate_id": value.candidate_id,
            "status": str(value.status),
            "reason": value.reason,
            "failed_stage": None if value.failed_stage is None else str(value.failed_stage),
        }
    if isinstance(value, dict):
        return {key: encode_state(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [encode_state(item) for item in value]
    return value


def decode_state(value):
    """Rebuild history objects from stable fields. Already restored objects stay unchanged."""
    if isinstance(value, AttemptSummary):
        return value
    if isinstance(value, dict):
        if _HISTORY_REQUIRED <= value.keys() and set(value) <= _HISTORY_KEYS:
            stage = value.get("failed_stage")
            return AttemptSummary(
                value["attempt_id"],
                value.get("parent_id"),
                value.get("candidate_id"),
                AttemptStatus(value["status"]),
                value["reason"],
                None if stage is None else Stage(stage),
            )
        return {key: decode_state(item) for key, item in value.items()}
    if isinstance(value, list):
        return [decode_state(item) for item in value]
    return value


def require_version(version, expected=1):
    if version != expected:
        raise UnsupportedStateVersion(version)


def history_snapshots(history):
    found = []
    for item in history or ():
        parent = item.parent_id if isinstance(item, AttemptSummary) else item.get("parent_id")
        candidate = item.candidate_id if isinstance(item, AttemptSummary) else item.get("candidate_id")
        if parent:
            found.append(parent)
        if candidate:
            found.append(candidate)
    return found


class BaseCheckpoint:
    method = ""
    state_version = 1
    readable_from = frozenset()
    lineage = None
    screened_history = False
    attach_without_nodes = False
    filter_experiences = False

    def lineage_mode(self, diagnosis_history):
        if self.lineage == "tree":
            return "tree"
        if self.lineage == "query" or diagnosis_history:
            return "query"
        return None

    @staticmethod
    def dump(state, *, index=0, baseline="baseline"):
        payload = encode_state(state)
        snapshots = tuple(state.get("versions") or ()) if isinstance(state, dict) else ()
        return SavedState(payload, snapshots, ())

    def load(self, payload, version):
        require_version(version, self.state_version)
        if not isinstance(payload, dict):
            raise ValueError("Checkpoint state must be an object")
        return decode_state(payload)

    @staticmethod
    def plan_import(state, context):
        return ImportPlan()

    @staticmethod
    def display(state):
        if not isinstance(state, dict):
            return dict(population=None, current_version=None)
        return dict(population=state.get("versions"), current_version=state.get("current"))

    @staticmethod
    def witness_id(completed_round):
        return None

    @staticmethod
    def decision_rounds(archive):
        return {}

    def projections(self, archive):
        from corsi.kernel.state.candidates import CandidateTree

        tree = CandidateTree(archive)
        if self.lineage == "tree":
            return tree.committed_nodes()
        return tree.query()

    @staticmethod
    def round_number(node, match, decisions):
        number = node.get("round")
        if number is None and match:
            number = int(match[1]) + 1
        return number


class JsonCheckpoint(BaseCheckpoint):
    """JSON state for a method that has not declared its own checkpoint module."""

    def __init__(self, method):
        self.method = method
        self.readable_from = frozenset({method})
