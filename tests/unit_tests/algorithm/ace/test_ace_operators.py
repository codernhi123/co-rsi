# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Consolidated unit tests for ACE diagnosis, evidence budget, playbook edits, and curation."""

from __future__ import annotations

import json
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from corsi.algorithm.ace.operators.diagnose.ace_reflection_diagnoser import ACEReflectionDiagnoser
from corsi.algorithm.ace.operators.optimize.ace_playbook_mutator import ACEPlaybookMutator
from corsi.algorithm.ace.operators.optimize.ace_playbook_updater import ACEPlaybookUpdater
from corsi.algorithm.ace.playbook import MARKER
from corsi.algorithm.gepa.operators.diagnose.gepa_reflection_diagnoser import GEPAReflectionDiagnoser
from corsi.contracts.models import DiagnosisReport, DiagnosticFinding, OperatorContext, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.diagnose.component_rca import _train
from corsi.orchestration.operator.shared.evidence import bounded_evidence, public_task_evidence
from corsi.orchestration.operator.shared.optimization_object import read_object
from corsi.substrate.configuration import ConfigurationError
from tests.support.rollout_report import report
from tests.support.structured_operator_inputs import Model, obj

pytestmark = pytest.mark.unit


def _diagnosis():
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


def _rollout(count=32):
    return dict(
        split="train",
        snapshot_id="parent",
        evaluation_id="train",
        items=[
            dict(
                task_id=f"task-{i}",
                status="graded",
                scores=dict(correct=0),
                calls=[
                    dict(
                        stage="execute",
                        result=dict(
                            output=dict(
                                task_prompt=f"Question {i}",
                                answer=f"Wrong {i}",
                                error=None,
                                trace=[dict(text='\\"\n中文' * 30000)],
                                private_judge="DO_NOT_SEND",
                            )
                        ),
                    )
                ],
            )
            for i in range(count)
        ],
    )


def test_invalid_diagnosis_object_fails_before_model():
    dc, mc, kind = ACEReflectionDiagnoser, ACEPlaybookMutator, "playbook"
    model = Model()
    with pytest.raises(InvalidOperatorOutput):
        dc({"instructions": ["main.py"]}, obj(kind)).diagnose(
            ScopeView("p", {}),
            report(),
            OperatorContext(call_id="a", llm=model, record=lambda *a: None),
        )
    assert model.messages == []
    wrong_kind = "instruction" if kind == "playbook" else "playbook"
    with pytest.raises(ConfigurationError):
        dc({"instructions": ["main.py"]}, obj(wrong_kind))
    with pytest.raises(ConfigurationError):
        mc("Improve", obj(wrong_kind))


def test_component_and_opro_reserve_each_task_question_answer_and_valid_trace():
    source = _rollout()
    before = deepcopy(source)
    result = _train(source, 30000)
    assert len(result["items"]) == 32
    for index, item in enumerate(result["items"]):
        output = item["outputs"][0]
        assert output["task_prompt"] == f"Question {index}"
        assert output["answer"] == f"Wrong {index}"
        assert json.loads(output["trace"]) is not None
        assert "truncated" in output["trace"]
        assert item["scores"] == dict(correct=0)
    assert source == before
    assert "DO_NOT_SEND" not in json.dumps(result)


def test_gepa_keeps_sampling_policy_and_late_task_evidence(monkeypatch):
    monkeypatch.setattr("corsi.orchestration.operator.diagnose._method.MethodDiagnoser.prepare_input", lambda *args: {})
    source = _rollout(3)
    source["items"][0]["scores"]["correct"] = 1
    ctx = SimpleNamespace(
        config=dict(
            primary_metric="correct", population=json.dumps(dict(skip_perfect_score=True, max_evidence_chars=24000))
        )
    )
    data = GEPAReflectionDiagnoser.__new__(GEPAReflectionDiagnoser).prepare_input(None, source, ctx)
    evidence = json.loads(data["rollout"]["evidence"])
    assert [i["task_id"] for i in evidence] == ["task-1", "task-2"]
    assert evidence[-1]["outputs"][0]["answer"] == "Wrong 2"
    assert data["rollout"]["evidence_truncated"] is True


def test_public_projection_is_valid_json_with_explicit_bounded_size():
    limit = 20
    text = bounded_evidence(public_task_evidence(_rollout(3)["items"], {}), limit)
    json.loads(text)
    assert len(text) <= limit


def test_method_prompts_and_real_candidate_edits(solver_workspace):
    native = True
    dc, mc, kind, marker = (ACEReflectionDiagnoser, ACEPlaybookMutator, "playbook", "ACE")
    store, root, scope = solver_workspace
    old = '{"entries":[{"id":"old","content":"Keep interfaces"}]}'
    new = '{"entries":[{"id":"old","content":"Keep interfaces"},{"id":"new","content":"Check edge cases"}]}'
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
    result = dc({"instructions": ["main.py"]}, obj(kind)).diagnose(
        view,
        report(),
        OperatorContext(call_id="a", llm=model, record=records.__setitem__, state=History()),
    )
    with store.edit(root, scope) as candidate:
        candidate.write_bytes("main.py", old.encode())
        mc("Improve instructions", obj(kind)).optimize(
            candidate, result, OperatorContext(call_id="a", llm=model, record=records.__setitem__)
        )
        assert candidate.read_bytes("main.py").decode() == new
    assert len(model.messages) == 2
    assert f"[{marker}: diagnose]" in model.messages[0][0]["content"]
    assert f"[{marker}: optimize]" in model.messages[1][0]["content"]
    payload = json.loads(model.messages[1][1]["content"])
    assert payload["optimization_object"] == obj(kind)
    assert payload["findings"][0]["paths"] == ["main.py"]
    assert records["mutation-input"]["messages"] == model.messages[1]


def test_invalid_playbook_contents():
    content = b'{"entries":[{"id":"x","content":"a"},{"id":"x","content":"b"}]}'
    with pytest.raises(InvalidOperatorOutput):
        read_object({"main.py": content}, obj("playbook"))


def test_ace_cannot_remove_change_or_reorder_old_entries(solver_workspace):
    entries = [dict(id="old", content="Changed")]
    store, root, scope = solver_workspace
    old = b'{"entries":[{"id":"old","content":"Keep"}]}'
    with store.edit(root, scope) as candidate:
        candidate.write_bytes("main.py", old)
        model = Model(dict(operations=[dict(op="write", path="main.py", content=json.dumps(dict(entries=entries)))]))
        with pytest.raises(InvalidOperatorOutput, match="preserve"):
            ACEPlaybookMutator("Improve", obj("playbook")).optimize(
                candidate,
                _diagnosis(),
                OperatorContext(call_id="a", llm=model, record=lambda *a: None),
            )
        assert candidate.read_bytes("main.py") == old


def test_native_ace_tally_is_model_free_and_curation_edits_only_alternate_prompt():
    path = "prompts/alternate.md"
    candidate = Mock()
    candidate.access.return_value = "editable"
    original = ("Keep behavior" + MARKER + "[prob-00001] helpful=0 harmful=0 :: Check inputs\n").encode()
    files = {path: original, "prompts/system.md": b"Unrelated"}
    candidate.read_bytes.side_effect = files.__getitem__
    candidate.write_bytes.side_effect = files.__setitem__
    model = Model(
        *(
            dict(operations=[dict(type="ADD", section="general", content=lesson)])
            for lesson in ("Return exact format", "Validate each field")
        )
    )
    updater = ACEPlaybookUpdater("Improve", obj(paths=[path]))
    diagnosis = DiagnosisReport("root", "Formatting")
    reflection = dict(
        source_snapshot_id="root",
        bullet_tags=[dict(id="prob-00001", tag="helpful")],
        reflection="Inspect format",
        evidence="Question and failed output",
    )
    ace = json.dumps(dict(edit_budget=4, playbook_token_budget=8000))
    updater.optimize(
        candidate,
        diagnosis,
        OperatorContext(
            call_id="tally-empty",
            llm=model,
            record=lambda *_: None,
            config=dict(step=0, ace=ace),
        ),
        operation="tally",
        reflection=dict(reflection, bullet_tags=[]),
    )
    assert not model.messages
    candidate.write_bytes.assert_not_called()

    for step in range(2):
        for phase in ("tally", "curate"):
            updater.optimize(
                candidate,
                diagnosis,
                OperatorContext(
                    call_id=phase,
                    llm=model,
                    record=lambda *_: None,
                    config=dict(step=step, ace=ace),
                ),
                operation=phase,
                reflection=reflection,
            )
            if phase == "tally":
                assert len(model.messages) == step
                assert f"helpful={step + 1}".encode() in files[path]
        assert len(model.messages) == step + 1
        request = model.messages[-1]
        assert "[ACE: curate]" in request[0]["content"]
        material = json.loads(request[1]["content"])
        assert material["reflection"] == "Inspect format"
        assert material["evidence"] == "Question and failed output"
        assert f"helpful={step + 1}" in material["playbook"]
        if step:
            assert "Return exact format" in material["playbook"]

    assert candidate.write_bytes.call_count == 4
    assert files[path].startswith(("Keep behavior" + MARKER).encode())
    assert b"helpful=2" in files[path]
    assert b"Return exact format" in files[path] and b"Validate each field" in files[path]
    assert files["prompts/system.md"] == b"Unrelated"


def test_ace_playbook_updater_generic_edit_task_fallback():
    from corsi.contracts.models import EditTask

    path = "prompts/alternate.md"
    files = {path: b"old prompt\n"}

    class _WS:
        parent_id = "root"

        @staticmethod
        def list_paths():
            return (path,)

        @staticmethod
        def access(p):
            return "editable" if p == path else "readonly"

        @staticmethod
        def read_bytes(p):
            return files[p]

        @staticmethod
        def write_bytes(p, data):
            files[p] = data

    model = Model(dict(operations=[dict(op="write", path=path, content="new prompt\n")]))
    updater = ACEPlaybookUpdater("Improve", obj(paths=[path]))
    updater.edit(
        _WS(),
        EditTask(focus_paths=(path,), instruction="Tighten alternate prompt"),
        OperatorContext(call_id="generic", config={}, llm=model, record=lambda *_: None),
    )
    assert files[path] == b"new prompt\n"
    assert len(model.messages) == 1
