# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed artifact provenance and final candidate values at Filter dispatch."""

import hashlib
from types import SimpleNamespace

import pytest

from corsi.contracts.models import ArtifactRef, OperatorContext, ScopeSpec, ScopeView
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.kernel.dispatch.worker import encode
from corsi.kernel.hotfix import RoundConfiguration
from corsi.kernel.scheduling import Coordinator
from corsi.orchestration.operator.filter.resource_guard import ResourceGuard
from corsi.orchestration.operators import OperatorBindings
from corsi.orchestration.runtime import BoundOperator, OrchestrationRuntime
from corsi.substrate.storage.scope_guard import ScopeGuard


@pytest.mark.parametrize(
    "scenario, error",
    [
        ("good", None),
        ("missing", "Required artifact missing"),
        ("corrupted", "Artifact integrity mismatch"),
        ("uncommitted", "not a committed successful call"),
        ("wrong_stage", "not visible"),
        ("wrong_candidate", "different candidate"),
    ],
)
def test_managed_artifact_checks_the_exact_committed_source(tmp_path, scenario, error):
    content = b'{"changes":[]}'
    path = tmp_path / "delivery.json"
    path.write_bytes(b"{}" if scenario == "corrupted" else content)
    refs = {"event": {"artifacts": [{"path": path.name, "sha256": hashlib.sha256(content).hexdigest()}]}}
    records = {"producer:artifacts:0": refs, "consumer:start": {"event": {}}}
    facts = {
        "producer": {},
        "producer:execution:0": {"status": "completed"},
        "call:producer:identity": {"stage": "gate" if scenario == "wrong_stage" else "optimize"},
        "call:producer:terminal": {
            "status": "completed",
            "value": encode({"snapshot_id": "another" if scenario == "wrong_candidate" else "edited"}),
        },
    }
    if scenario == "uncommitted":
        facts["call:producer:terminal"] = {"status": "failed"}

    def operator_steps(attempt, stage, args, validate, **kwargs):
        yield from ()
        return validate(args[0].inputs)

    def put_fact(key, value):
        records.setdefault(f"runtime:{key}", {"event": {"artifacts": []}})
        return facts.setdefault(key, value)

    operators = {"filter": {}, "gate": {}}
    runtime = OrchestrationRuntime(
        SimpleNamespace(
            journal=SimpleNamespace(
                get=facts.get,
                put=put_fact,
                key=lambda key: key,
                event=lambda *a, **kw: None,
            ),
            archive=SimpleNamespace(get=records.get, append=lambda *a, **kw: None, directory=tmp_path, run_id="test-run"),
            config={"max_retries": 0, "operators": operators},
            model=None,
            operators=operators,
            events=None,
            coordinator=Coordinator(None),
            operator_steps=operator_steps,
            runtime_schema_version=1,
            stop_reason=lambda: None,
            checkpoint=lambda _: None,
        )
    )
    runtime._kernel.round_configuration = RoundConfiguration(runtime._kernel)
    source = ArtifactRef("producer", "absent" if scenario == "missing" else "delivery")
    item = dict(
        attempt="consumer",
        ctx=OperatorContext(call_id="consumer"),
        mutation={"snapshot_id": "edited"},
        artifacts={"manifest": source},
    )

    def bound_operator(stage):
        return BoundOperator(
            stage,
            lambda value: (value["attempt"], [value["ctx"]], None),
            lambda value, _: value,
            managed_inputs=True,
        )

    if error:
        with pytest.raises(InvalidOperatorOutput, match=error):
            runtime.call(bound_operator("filter"), stage_input=item, key="consumer:filter")
    else:
        assert runtime.call(bound_operator("filter"), stage_input=item, key="consumer:filter") == {
            "manifest": {"changes": []}
        }
        report = {"snapshot_id": "edited"}
        assert runtime.call(
            bound_operator("gate"), stage_input=dict(item, child_report=report), key="consumer:gate"
        ) == {"manifest": {"changes": []}}
        assert item["ctx"].inputs == {}


@pytest.mark.parametrize("tool_value, duplicate", [(b"", True), (None, False), (b"new", False)])
def test_final_values_use_all_selected_parameters_and_scope(tool_value, duplicate):
    candidate_files = {"prompt": b"same", "other": b"outside", "secret": b"hidden"}
    if tool_value is not None:
        candidate_files["tool"] = tool_value
    snapshots = {
        "candidate": ScopeView("candidate", candidate_files),
        "other-parent-edit": ScopeView(
            "other-parent-edit",
            {"prompt": b"same", "tool": b"", "other": b"reference", "secret": b"hidden"},
        ),
        "parent": ScopeView("parent", {"prompt": b"old", "tool": b"new"}),
    }
    kernel = SimpleNamespace(
        scope=ScopeGuard(ScopeSpec(("prompt", "tool", "other"), no_access_globs=("secret",))),
        snapshots=SimpleNamespace(load=snapshots.__getitem__, view=lambda snapshot, scope: snapshot),
        operators={
            "filter": {"module": ResourceGuard.__module__, "name": "ResourceGuard"},
            "optimize": {
                "config": {
                    "optimization_object": {
                        "kind": "resources",
                        "paths": ["tool", "prompt", "secret"],
                    }
                }
            },
        },
        change_history=lambda _: (),
    )
    _, arguments, _ = OperatorBindings(kernel).filter.prepare(
        dict(
            attempt="check",
            parent="parent",
            comparison_versions=("parent", "other-parent-edit"),
            mutation=dict(snapshot_id="candidate", diff=encode(())),
            report=dict(split="train", items=[]),
            history=(),
            ctx=OperatorContext(call_id="check"),
        )
    )
    assert tuple(arguments[-1].inputs["candidate_values"]) == ("prompt", "tool")
    decision = ResourceGuard().check(*arguments)
    assert decision.accepted is not duplicate
    if duplicate:
        assert decision.reason == "duplicate_instruction"


@pytest.mark.parametrize("match", ["earlier_round", "same_round", "failed_or_self"])
def test_generic_comparison_uses_prior_screened_contents_without_self(match):
    from corsi.contracts.models import AttemptStatus, AttemptSummary, FileChange

    snapshots = {
        name: ScopeView(name, {"prompt.txt": content})
        for name, content in {
            "root": b"initial",
            "parent": b"new parent",
            "earlier": b"earlier low-scoring edit",
            "sibling": b"same round edit",
            "failed": b"failed candidate",
            "current": {
                "earlier_round": b"earlier low-scoring edit",
                "same_round": b"same round edit",
                "failed_or_self": b"failed candidate",
            }[match],
        }.items()
    }
    loaded = []

    def load(snapshot_id):
        loaded.append(snapshot_id)
        return snapshots[snapshot_id]

    kernel = SimpleNamespace(
        scope=ScopeGuard(ScopeSpec(("prompt.txt",))),
        snapshots=SimpleNamespace(load=load, view=lambda snapshot, scope: snapshot),
        journal={"run": {"root_id": "root"}},
        operators={
            "filter": {"module": ResourceGuard.__module__, "name": "ResourceGuard"},
            "optimize": {"config": {}},
        },
        change_history=lambda _: (),
    )
    history = (
        AttemptSummary("prior", "root", "earlier", AttemptStatus.REJECTED_GATE, "low score"),
        AttemptSummary("failure", "root", "failed", AttemptStatus.FAILED, "execution failed"),
    )
    _, args, _ = OperatorBindings(kernel).filter.prepare(
        dict(
            attempt="current-attempt",
            parent="parent",
            mutation=dict(snapshot_id="current", diff=encode((FileChange("prompt.txt", "modified"),))),
            report=dict(split="train", items=[]),
            history=history,
            screened_siblings=("sibling",),
            ctx=OperatorContext(call_id="current-attempt"),
        )
    )
    assert loaded == ["parent", "current", "root", "parent", "earlier", "sibling"]
    assert args[-1].inputs["reference_values"] == [
        dict(snapshots[name].files) for name in ("root", "parent", "earlier", "sibling")
    ]
    decision = ResourceGuard().check(*args)
    assert decision.accepted is (match == "failed_or_self")
    if match != "failed_or_self":
        assert decision.reason == "duplicate_instruction"
