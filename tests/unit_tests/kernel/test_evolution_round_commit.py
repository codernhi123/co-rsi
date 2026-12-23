# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Round transaction boundary tested directly, without executing any operators."""

import copy
from types import SimpleNamespace

import pytest

from corsi.contracts.models import Decision, ParentSelection
from corsi.kernel.dispatch.worker import encode
from corsi.orchestration.runtime import OrchestrationRuntime
from tests.support.rollout_report import report


def runtime():
    facts, terminals, starts, records, calls = {}, {}, {}, {}, []
    rows = []
    for i in range(2):
        attempt, candidate = f"attempt-0-branch-{i}", f"child{i}"
        parent_report, child_report = report("root", split="val"), report(candidate, split="val")
        decision = Decision(True, "correct")
        rows.append(
            dict(
                attempt=attempt,
                parent="root",
                candidate=candidate,
                decision=decision,
                reports=(parent_report, child_report),
            )
        )
        facts[f"{attempt}:gate"] = dict(value=encode(decision))
        facts[f"call:{attempt}:gate:identity"] = dict(
            stage="gate", role="gate", input=encode(dict(parent_report=parent_report, child_report=child_report))
        )
        facts[f"{attempt}:optimize"] = dict(value=encode({"snapshot_id": candidate}))
        facts[f"{attempt}:filter"] = dict(value=encode(Decision(True, "valid")))
        facts[f"call:{attempt}:filter:identity"] = dict(
            input=encode(dict(parent="root", mutation={"snapshot_id": candidate}))
        )
        starts[f"{attempt}:start"] = {"event": {"metadata": {"evolution_round": "r0"}}}

    def terminal(attempt, status, reason, **fields):
        value = dict(status=status, reason=reason, **fields)
        if attempt in terminals:
            assert terminals[attempt] == value
        terminals[attempt] = value
        calls.append(("terminal", attempt))

    def put(key, value):
        if key in records:
            assert records[key] == value
        records[key] = value
        calls.append(("commit", key))
        return value

    kernel = SimpleNamespace(
        journal=SimpleNamespace(get=facts.get, put=put),
        archive=SimpleNamespace(run_id="run", get=starts.get),
        formal_evaluation_conditions=lambda split, **_: report("root", split=split)["conditions"],
        record_terminal=terminal,
        checkpoint=lambda _: None,
    )
    rt = OrchestrationRuntime(kernel)

    def snapshot(_):
        return SimpleNamespace(parent_id="root")

    rt.snapshot = snapshot

    def parent(_):
        return "root"

    rt.parent = parent
    rt.terminal = terminals.get

    def version_state():
        return {"population": ["root"]}

    rt.version_state = version_state
    known = [r for row in rows for r in row["reports"]]

    def recorded(value):
        if value not in known:
            raise ValueError("unrecorded report")

    rt.require_recorded_report = recorded
    return rt, kernel, rows, facts, records, calls


def test_commit_validates_all_then_publishes_once_and_can_replay():
    rt, _, rows, _, records, calls = runtime()
    value = rt.commit_evolution_round("r0", rows, attempts=[r["attempt"] for r in rows], selected="child1")
    assert value["retained"] == ["child0", "child1"]
    assert [c[0] for c in calls] == ["terminal", "terminal", "commit"]
    assert rt.commit_evolution_round("r0", rows, attempts=[r["attempt"] for r in rows], selected="child1") == value


def test_invalid_second_branch_never_publishes_first():
    for fault in ("filter", "mutation", "gate", "selected", "unfinished", "round", "evidence"):
        rt, kernel, rows, facts, records, calls = runtime()
        attempt = rows[1]["attempt"]
        selected = "child1"
        attempts = [r["attempt"] for r in rows]
        if fault == "filter":
            facts[f"{attempt}:filter"]["value"] = encode(Decision(False, "bad"))
        if fault == "mutation":
            facts[f"{attempt}:optimize"]["value"] = encode({"snapshot_id": "other"})
        if fault == "gate":
            facts[f"{attempt}:gate"]["value"] = encode(Decision(False, "bad"))
        if fault == "selected":
            selected = "unretained"
        if fault == "unfinished":
            rows = rows[:1]
        if fault == "round":

            def conflicting_round(_):
                return {"event": {"metadata": {"evolution_round": "wrong"}}}

            kernel.archive.get = conflicting_round
        if fault == "evidence":
            rows = copy.deepcopy(rows)
            rows[1]["reports"][1]["evaluation_id"] = "unrecorded"
        with pytest.raises(ValueError):
            rt.commit_evolution_round("r0", rows, attempts=attempts, selected=selected)
        assert calls == [] and records == {}


def test_interrupted_terminal_publication_can_resume():
    rt, kernel, rows, _, records, calls = runtime()
    original = kernel.record_terminal

    def interrupted(attempt, *args, **kwargs):
        if attempt == rows[1]["attempt"]:
            raise OSError("power loss")
        return original(attempt, *args, **kwargs)

    kernel.record_terminal = interrupted
    with pytest.raises(OSError):
        rt.commit_evolution_round("r0", rows, attempts=[r["attempt"] for r in rows], selected="root")
    assert records == {} and len(calls) == 1
    kernel.record_terminal = original
    value = rt.commit_evolution_round("r0", rows, attempts=[r["attempt"] for r in rows], selected="root")
    assert value["selected"] == "root" and len(records) == 1


def test_multi_parent_selection_has_no_implicit_single_parent():
    selection = dict(value=encode(ParentSelection(("a", "b"), ("x", "y"))))
    kernel = SimpleNamespace(
        archive=SimpleNamespace(get=lambda _: None),
        journal=SimpleNamespace(get=lambda key: selection if key.endswith(":select") else None),
    )
    rt = OrchestrationRuntime(kernel)
    assert rt.parent("attempt-0-selection") is None
