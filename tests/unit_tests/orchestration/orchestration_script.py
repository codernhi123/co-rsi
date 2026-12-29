# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Script only the durable runtime boundary for policy tests."""

from itertools import count
from types import SimpleNamespace
from unittest.mock import Mock

from corsi.contracts.models import OperatorContext, VersionSummary


def scripted_runtime(*, candidate="child", guard=True, gate=True):
    """Only script boundary results; production code owns every decision."""
    results = dict(
        select=SimpleNamespace(parent_id="root"),
        rollout=SimpleNamespace(reuse_result_id=None, task_ids=("train",), task_pool=None),
        diagnose=object(),
        optimize=(SimpleNamespace(snapshot_id=candidate or "root"), SimpleNamespace(tool_artifacts=())),
        filter=SimpleNamespace(accepted=guard, reason="guard"),
        gate=SimpleNamespace(accepted=gate, reason="gate"),
    )
    rt = Mock(
        spec=[
            "compute",
            "edit",
            "rollout",
            "operator_spec",
            "resolve_operators",
            "view",
            "state",
            "artifact",
            "context",
            "versions",
            "selection_versions",
            "rollout_input",
            "record_candidate",
            "finish_attempt",
            "gate_reports",
            "conclude_gate",
            "evaluate",
            "finish",
            "stop_reason",
            "max_attempts",
            "run_seed",
            "rounds",
            "terminal",
            "started",
            "start",
            "record_experience",
            "fail",
            "tasks",
            "config",
            "register_parent",
            "metric_calls",
            "inherited_metric_calls",
            "validation_report",
            "promote",
            "record",
            "load_record",
            "finish_selected",
            "import_round",
            "commit_round",
            "snapshot",
        ]
    )
    rt.operator_spec.side_effect = lambda slot: slot
    rt.resolve_operators.return_value = {
        name: name for name in ("select", "rollout", "diagnose", "optimize", "filter", "gate")
    }
    rt.view.side_effect = lambda sid: sid
    rt.state = SimpleNamespace(view=lambda sid: sid, diff=lambda cand, against=None: SimpleNamespace(files=()))
    rt.artifact.return_value = None
    rt.rollout_input.side_effect = lambda attempt, parent, ctx: {"tasks": (), "cached": ()}
    rt.rollout.return_value = SimpleNamespace(report={"evidence": "train"})
    rt.compute.side_effect = lambda key, op, **kwargs: results[op]
    rt.edit.side_effect = lambda key, parent, op, **kwargs: results[op]
    rt.context.return_value = OperatorContext(call_id="attempt-0")

    def versions(ids):
        return tuple(VersionSummary(v, val_score=0.5) for v in ids)

    rt.versions.side_effect = versions
    rt.selection_versions.side_effect = lambda attempt, ids: versions(ids)
    rt.load_record.return_value = None
    rt.gate_reports.return_value = ({"child": True}, {"parent": True})
    rt.evaluate.return_value = {"complete": True}
    rt.import_round.return_value = (0, None)
    rt.inherited_metric_calls.return_value = 0
    rt.stop_reason.return_value = None

    def rounds(method, start=0, *, divisor=1, limit="run"):
        maximum = rt.max_attempts // divisor if limit == "run" else limit
        return count(start) if maximum is None else iter(range(start, maximum))

    rt.rounds.side_effect = rounds
    rt.max_attempts = 1
    rt.run_seed = 0
    rt.started.return_value = False
    return rt
