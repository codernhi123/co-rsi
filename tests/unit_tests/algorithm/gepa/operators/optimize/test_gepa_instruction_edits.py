# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GEPA prompt handoff and atomic instruction edits."""

import json

import pytest

from corsi.algorithm.gepa.operators.diagnose.gepa_reflection_diagnoser import GEPAReflectionDiagnoser
from corsi.algorithm.gepa.operators.optimize.gepa_instruction_mutator import GEPAInstructionMutator
from corsi.contracts.interfaces import DiagnoseContext, OptimizeContext
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.substrate.configuration import ConfigurationError
from tests.support.rollout_report import report
from tests.support.structured_operator_inputs import Model, obj

pytestmark = pytest.mark.unit


def diagnosis():
    return DiagnosisReport(
        "parent",
        "Improve reusable guidance",
        (
            DiagnosticFinding(
                "Train failure",
                "Missing instruction",
                ("t0",),
                ("main.py",),
                ("instructions",),
                "Limited evidence",
            ),
        ),
    )


def test_method_prompts_and_real_candidate_edits(solver_workspace):
    native = True
    dc, mc, kind, marker = (GEPAReflectionDiagnoser, GEPAInstructionMutator, "instruction", "GEPA")
    store, root, scope = solver_workspace
    old = '{"entries":[{"id":"old","content":"Keep interfaces"}]}' if kind == "playbook" else "Follow interfaces."
    new = (
        '{"entries":[{"id":"old","content":"Keep interfaces"},{"id":"new","content":"Check edge cases"}]}'
        if kind == "playbook"
        else "Follow interfaces. Check edge cases."
    )
    finding = dict(
        observation="Train failure",
        hypothesis="Missing guidance",
        task_ids=["t0"],
        paths=["main.py"],
        components=["instructions"],
        insufficient_evidence="Limited",
    )
    model = Model(
        dict(summary="Reflect", findings=[finding]),
        dict(operations=[dict(op="write", path="main.py", content=new)]),
        native=native,
    )
    records = {}

    class History:
        @staticmethod
        def query(request):
            return dict(content="[]", total_chars=2, next_offset=None)

    view = ScopeView("parent", {"main.py": old.encode()})
    config = {}
    rollout = report()
    if dc is GEPAReflectionDiagnoser:
        config = dict(
            primary_metric="score",
            population=json.dumps(dict(skip_perfect_score=False, max_evidence_chars=24000)),
            train_inputs=json.dumps(
                {"t0": {"question": "public train question"}, "g0": {"question": "held-out question"}}
            ),
        )
    result = dc({"instructions": ["main.py"]}, obj(kind)).diagnose(
        view,
        rollout,
        DiagnoseContext(call_id="a", model=model, record=records.__setitem__, history=History(), config=config),
    )
    with store.edit(root, scope) as candidate:
        candidate.write_bytes("main.py", old.encode())
        mc("Improve instructions", obj(kind)).optimize(
            candidate, result, OptimizeContext(call_id="a", model=model, record=records.__setitem__)
        )
        assert candidate.read_bytes("main.py").decode() == new
    assert len(model.messages) == 2
    assert f"[{marker}: diagnose]" in model.messages[0][0]["content"]
    assert f"[{marker}: optimize]" in model.messages[1][0]["content"]
    payload = json.loads(model.messages[1][1]["content"])
    assert payload["optimization_object"] == obj(kind)
    assert payload["findings"][0]["paths"] == ["main.py"]
    assert records["mutation-input"]["messages"] == model.messages[1]
    if dc is GEPAReflectionDiagnoser:
        diagnosis = json.loads(model.messages[0][1]["content"])
        evidence = json.loads(diagnosis["rollout"]["evidence"])
        assert [row["task_id"] for row in evidence] == ["t0", "t1"]
        assert evidence[0]["input"] == {"question": "public train question"}
        assert all("held-out question" not in message[1]["content"] for message in model.messages)


def test_object_failure_precedes_mutation_model(solver_workspace):
    paths = ["reference.txt"]
    store, root, scope = solver_workspace
    model = Model()
    with store.edit(root, scope) as candidate:
        with pytest.raises(InvalidOperatorOutput):
            GEPAInstructionMutator("Improve", obj(paths=paths)).optimize(
                candidate,
                diagnosis(),
                OptimizeContext(call_id="a", model=model, record=lambda *a: None),
            )
    assert model.messages == []


@pytest.mark.parametrize(
    "ops",
    [
        [
            dict(op="write", path="main.py", content="Changed"),
            dict(op="write", path="new.md", content="extra"),
        ],
        [dict(op="delete", path="main.py")],
    ],
)
def test_invalid_batch_does_not_apply_any_operation(solver_workspace, ops):
    store, root, scope = solver_workspace
    model = Model(dict(operations=ops))
    with store.edit(root, scope) as candidate:
        before = candidate.read_bytes("main.py")
        with pytest.raises((InvalidOperatorOutput, RuntimeError)):
            GEPAInstructionMutator("Improve", obj()).optimize(
                candidate,
                diagnosis(),
                OptimizeContext(call_id="a", model=model, record=lambda *a: None),
            )
        assert candidate.read_bytes("main.py") == before


def test_object_must_be_declared_and_history_is_strict_boolean():
    with pytest.raises(ConfigurationError):
        GEPAReflectionDiagnoser({"instructions": ["other.md"]}, obj())
    with pytest.raises(ConfigurationError):
        GEPAReflectionDiagnoser({"instructions": ["main.py"]}, obj(), history_enabled=None)
