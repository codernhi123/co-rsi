# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Joint diagnosis consumes every scoped parent once and rejects misrouted plans."""

import json
from types import SimpleNamespace

import pytest

from corsi.contracts.interfaces import OptimizeOperator
from corsi.contracts.models import DiagnosisReport, OperatorContext, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput, validate_joint_diagnosis
from corsi.orchestration.operator._agent_workspace import AgentWorkspaceRunner
from corsi.orchestration.operator.diagnose.joint_artifact import JointArtifactAgentDiagnoser
from corsi.orchestration.search.queries import compact_joint_branch_views
from tests.support.rollout_report import report


def plan(parents="abcd"):
    return dict(
        format="joint-diagnosis-v1",
        comparison="a and b use different tiling; c and d expose other bottlenecks",
        directions=[
            dict(
                branch_slot=i,
                parent_snapshot_id=p,
                direction=f"mechanism-{i}",
                rationale="comparative evidence",
                verification_plan="compile and check complete public suite",
            )
            for i, p in enumerate(parents)
        ],
    )


def branches(parents="abcd"):
    return [
        dict(branch_slot=i, parent=p, selection_reason="potential", feedback=report(p)) for i, p in enumerate(parents)
    ]


def test_one_agent_reads_all_parent_sources_feedback_and_tree(monkeypatch):
    calls, records = [], {}
    rows = branches()
    views = tuple(ScopeView(p, {"kernel.cpp": p.encode(), "context/task.json": b"{}"}) for p in "abcd")

    def deliver(self, owner, workspace, diagnosis, ctx, **kwargs):
        calls.append(ctx.call_id)
        manifest = json.loads(workspace.read_bytes("joint-context/manifest.json"))
        assert manifest["evolution_tree"]["revision"] == "tree-1"
        assert len(manifest["branches"]) == 4
        for i, p in enumerate("abcd"):
            path = f"joint-context/parents/{i}/kernel.cpp"
            assert workspace.read_bytes(path) == p.encode()
            assert workspace.access(path) == "readonly"
            assert manifest["branches"][i]["feedback"]["snapshot_id"] == p
            with pytest.raises(InvalidOperatorOutput):
                workspace.write_bytes(path, b"edited")
        workspace.write_bytes(workspace.report_path, json.dumps(plan()).encode())

    monkeypatch.setattr(AgentWorkspaceRunner, "execute", deliver)
    diagnoser = JointArtifactAgentDiagnoser()
    assert not isinstance(diagnoser, OptimizeOperator)
    result = diagnoser.diagnose(
        views[0],
        report("a"),
        OperatorContext(
            call_id="joint",
            record=records.__setitem__,
        ),
        joint_branches=rows,
        joint_parent_views=views,
        evolution_tree={"revision": "tree-1"},
    )
    assert calls == ["joint"]
    assert len(validate_joint_diagnosis(result, rows)["directions"]) == 4
    assert records["joint-diagnosis"]["comparison"] == result.summary


@pytest.mark.parametrize(
    "fault",
    [
        "missing",
        "wrong_parent",
        "bool_slot",
    ],
)
def test_invalid_joint_allocations_are_rejected(fault):
    value = plan()
    if fault == "missing":
        value["directions"].pop()
    if fault == "duplicate":
        value["directions"][1] = dict(value["directions"][0])
    if fault == "wrong_parent":
        value["directions"][0]["parent_snapshot_id"] = "b"
    if fault == "blank_direction":
        value["directions"][0]["direction"] = " "
    if fault == "blank_verification":
        value["directions"][0]["verification_plan"] = ""
    if fault == "no_comparison":
        value["comparison"] = ""
    if fault == "extra":
        value["directions"][0]["command"] = "arbitrary"
    if fault == "bool_slot":
        value["directions"][0]["branch_slot"] = False
    with pytest.raises(InvalidOperatorOutput):
        validate_joint_diagnosis(DiagnosisReport("a", value["comparison"], plan=json.dumps(value)), branches())


def test_bootstrap_requires_distinct_directions_for_repeated_parent():
    value = plan("aaaa")
    assert (
        len(
            validate_joint_diagnosis(
                DiagnosisReport("a", value["comparison"], plan=json.dumps(value)), branches("aaaa")
            )["directions"]
        )
        == 4
    )
    value["directions"][1]["direction"] = value["directions"][0]["direction"]
    with pytest.raises(InvalidOperatorOutput):
        validate_joint_diagnosis(DiagnosisReport("a", value["comparison"], plan=json.dumps(value)), branches("aaaa"))


def test_binding_supplies_scope_views_and_only_public_train_feedback():
    source = {
        p: ScopeView(p, {"kernel.cpp": p.encode()}) for p in "abcd"
    }
    state = SimpleNamespace(view=source.__getitem__)
    rows = [dict(branch_slot=i, parent=p, selection_reason="potential", feedback=report(p)) for i, p in enumerate("abcd")]
    compact_rows, compact_views = compact_joint_branch_views(state, "a", rows)
    assert len(compact_views) == 4
    assert all("secret.txt" not in v.files for v in compact_views)
    assert [row["parent"] for row in compact_rows] == list("abcd")


def test_repeated_parent_shares_knowledge_once_without_losing_source(monkeypatch):
    knowledge = b"knowledge" * 1000
    view = ScopeView(
        "a", {"kernel.cpp": b"actual source", "context/task.json": b"{}", "context/knowledge/k.md": knowledge}
    )
    state = SimpleNamespace(view=lambda _: view)
    rows = [dict(branch_slot=i, parent="a", selection_reason="potential", feedback=report("a")) for i in range(4)]
    compact_rows, compact_views = compact_joint_branch_views(state, "a", rows)
    assert len(compact_views) == 1
    assert "context/knowledge/k.md" not in compact_views[0].files

    def deliver(self, owner, workspace, diagnosis, ctx, **kwargs):
        assert workspace.read_bytes("context/knowledge/k.md") == knowledge
        for i in range(4):
            assert workspace.read_bytes(f"joint-context/parents/{i}/kernel.cpp") == b"actual source"
        assert sum(k.endswith("context/knowledge/k.md") for k in workspace.files) == 1
        workspace.write_bytes(workspace.report_path, json.dumps(plan("aaaa")).encode())

    monkeypatch.setattr(AgentWorkspaceRunner, "execute", deliver)
    JointArtifactAgentDiagnoser().diagnose(
        view,
        rows[0]["feedback"],
        OperatorContext(
            call_id="joint",
            record=lambda *a: None,
        ),
        joint_branches=compact_rows,
        joint_parent_views=compact_views,
    )
