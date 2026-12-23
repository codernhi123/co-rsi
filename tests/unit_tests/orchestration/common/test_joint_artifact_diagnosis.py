# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Joint diagnosis consumes every scoped parent once and rejects misrouted plans."""

import json
from types import SimpleNamespace

import pytest

from corsi.contracts.interfaces import DiagnoseContext
from corsi.contracts.models import DiagnosisReport, OperatorContext, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput, validate_joint_diagnosis
from corsi.orchestration.operator.diagnose.joint_artifact import JointArtifactAgentDiagnoser
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from corsi.orchestration.operators import OperatorBindings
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

    def deliver(self, workspace, diagnosis, ctx):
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
        assert "joint_parent_views" not in ctx.inputs
        workspace.write_bytes(workspace.report_path, json.dumps(plan()).encode())

    monkeypatch.setattr(AgenticMutator, "optimize", deliver)
    result = JointArtifactAgentDiagnoser().diagnose(
        views[0],
        report("a"),
        DiagnoseContext(
            call_id="joint",
            inputs=dict(joint_branches=rows, joint_parent_views=views, evolution_tree={"revision": "tree-1"}),
            record=records.__setitem__,
        ),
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
        p: SimpleNamespace(snapshot_id=p, files={"kernel.cpp": p.encode(), "secret.txt": b"private"}) for p in "abcd"
    }
    kernel = SimpleNamespace(
        snapshots=SimpleNamespace(
            load=source.__getitem__,
            view=lambda s, scope: ScopeView(s.snapshot_id, {"kernel.cpp": s.files["kernel.cpp"]}),
        ),
        scope=object(),
        operators={
            "diagnose": {
                "module": "corsi.orchestration.operator.diagnose.joint_artifact",
                "name": "JointArtifactAgentDiagnoser",
                "config": {},
            }
        },
        experiences=lambda: (),
    )
    rows = [dict(branch_slot=i, parent=p, selection_reason="potential", report=report(p)) for i, p in enumerate("abcd")]
    for row in rows:
        row["report"]["items"][0]["calls"].append({"stage": "grade", "result": "private grading"})
    item = dict(
        attempt="attempt-0-diagnosis",
        parent="a",
        report=rows[0]["report"],
        joint_branches=rows,
        ctx=OperatorContext(call_id="joint"),
    )
    binding = OperatorBindings(kernel)
    _, args, _ = binding._diagnose(item)
    ctx = args[-1]
    assert len(ctx.inputs["joint_parent_views"]) == 4
    assert all("secret.txt" not in v.files for v in ctx.inputs["joint_parent_views"])
    assert "private grading" not in str(ctx.inputs["joint_branches"])
    rows[1]["report"] = report("c")
    with pytest.raises(ValueError):
        binding._diagnose(item)


def test_repeated_parent_shares_knowledge_once_without_losing_source(monkeypatch):
    knowledge = b"knowledge" * 1000
    view = ScopeView(
        "a", {"kernel.cpp": b"actual source", "context/task.json": b"{}", "context/knowledge/k.md": knowledge}
    )
    source = SimpleNamespace(snapshot_id="a")
    kernel = SimpleNamespace(
        snapshots=SimpleNamespace(load=lambda _: source, view=lambda *a: view),
        scope=None,
        operators={
            "diagnose": {
                "module": "corsi.orchestration.operator.diagnose.joint_artifact",
                "name": "JointArtifactAgentDiagnoser",
                "config": {},
            }
        },
        experiences=lambda: (),
    )
    rows = [dict(branch_slot=i, parent="a", selection_reason="potential", report=report("a")) for i in range(4)]
    _, args, _ = OperatorBindings(kernel)._diagnose(
        dict(
            attempt="joint",
            parent="a",
            report=rows[0]["report"],
            joint_branches=rows,
            ctx=OperatorContext(call_id="joint"),
        )
    )
    assert len(args[-1].inputs["joint_parent_views"]) == 1
    assert "context/knowledge/k.md" not in args[-1].inputs["joint_parent_views"][0].files

    def deliver(self, workspace, diagnosis, ctx):
        assert workspace.read_bytes("context/knowledge/k.md") == knowledge
        for i in range(4):
            assert workspace.read_bytes(f"joint-context/parents/{i}/kernel.cpp") == b"actual source"
        assert sum(k.endswith("context/knowledge/k.md") for k in workspace.files) == 1
        workspace.write_bytes(workspace.report_path, json.dumps(plan("aaaa")).encode())

    monkeypatch.setattr(AgenticMutator, "optimize", deliver)
    JointArtifactAgentDiagnoser().diagnose(
        args[0], args[1], DiagnoseContext(call_id="joint", inputs=args[-1].inputs, record=lambda *a: None)
    )
