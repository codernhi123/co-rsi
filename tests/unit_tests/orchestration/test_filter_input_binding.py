# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Managed artifact provenance and final candidate values on single-track primitives."""

import hashlib
from types import SimpleNamespace

import pytest

from corsi.contracts.models import (
    ArtifactRef,
    FileChange,
    OperatorContext,
    ScopeSpec,
    ScopeView,
)
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.capabilities import build_comparison_inputs, resolve_artifact_refs
from corsi.orchestration.operator.filter.resource_guard import ResourceGuard
from corsi.substrate.storage.scope_guard import ScopeGuard


@pytest.mark.parametrize(
    "scenario, error",
    [
        ("good", None),
        ("missing", "Required artifact missing"),
        ("corrupted", "Artifact integrity mismatch"),
        ("uncommitted", "has not been committed"),
        ("self_ref", "Invalid artifact source"),
    ],
)
def test_managed_artifact_checks_the_exact_committed_source(tmp_path, scenario, error):
    content = b'{"changes":[]}'
    path = tmp_path / "delivery.json"
    path.write_bytes(b"{}" if scenario == "corrupted" else content)
    refs = {"event": {"artifacts": [{"path": path.name, "sha256": hashlib.sha256(content).hexdigest()}]}}
    records = {"producer:artifacts:0": refs}
    facts = {} if scenario == "uncommitted" else {"producer": {"value": ["edited", {}]}}
    kernel = SimpleNamespace(
        journal=SimpleNamespace(get=facts.get),
        archive=SimpleNamespace(get=records.get, directory=tmp_path),
        config={"max_retries": 0},
    )
    source = ArtifactRef(
        "consumer:filter" if scenario == "self_ref" else "producer",
        "absent" if scenario == "missing" else "delivery",
    )
    extras = {"manifest": source}
    if error:
        with pytest.raises(InvalidOperatorOutput, match=error):
            resolve_artifact_refs(kernel, "consumer:filter", extras)
    else:
        assert resolve_artifact_refs(kernel, "consumer:filter", extras) == {"manifest": {"changes": []}}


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
    state_view = SimpleNamespace(view=snapshots.__getitem__)
    kernel = SimpleNamespace(
        scope=ScopeGuard(ScopeSpec(("prompt", "tool", "other"), no_access_globs=("secret",))),
        run_state=SimpleNamespace(view_for=lambda _role: state_view, records=lambda tiers=(): ()),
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
        journal=SimpleNamespace(get=lambda _k: None),
    )
    comp = build_comparison_inputs(
        kernel,
        "filter",
        "filter",
        candidate_id="candidate",
        parent_id="parent",
        comparison_snapshot_ids=("parent", "other-parent-edit"),
    )
    assert tuple(comp["candidate_values"]) == ("prompt", "tool")
    ctx = OperatorContext(
        call_id="check",
        state=SimpleNamespace(scope_spec=kernel.scope.spec),
    )
    decision = ResourceGuard().check(
        snapshots["parent"],
        snapshots["candidate"],
        (),
        dict(split="train", items=[]),
        ctx,
        candidate_values=comp["candidate_values"],
        reference_values=comp["reference_values"],
    )
    assert decision.accepted is not duplicate
    if duplicate:
        assert decision.reason == "duplicate_instruction"


@pytest.mark.parametrize("match", ["earlier_round", "same_round", "failed_or_self"])
def test_generic_comparison_uses_prior_screened_contents_without_self(match):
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

    def view(snapshot_id):
        loaded.append(snapshot_id)
        return snapshots[snapshot_id]

    state_view = SimpleNamespace(view=view)
    kernel = SimpleNamespace(
        scope=ScopeGuard(ScopeSpec(("prompt.txt",))),
        run_state=SimpleNamespace(
            view_for=lambda _role: state_view,
            records=lambda tiers=(): (
                SimpleNamespace(snapshot_id="earlier"),
            ),
        ),
        journal=SimpleNamespace(get=lambda k: {"root_id": "root"} if k == "run" else None),
        operators={
            "filter": {"module": ResourceGuard.__module__, "name": "ResourceGuard"},
            "optimize": {"config": {}},
        },
    )
    comp = build_comparison_inputs(
        kernel,
        "filter",
        "filter",
        candidate_id="current",
        parent_id="parent",
        screened_siblings=("sibling",),
    )
    assert loaded == ["current", "root", "parent", "earlier", "sibling"]
    assert comp["reference_values"] == [
        dict(snapshots[name].files) for name in ("root", "parent", "earlier", "sibling")
    ]
    ctx = OperatorContext(
        call_id="current-attempt",
        state=SimpleNamespace(scope_spec=kernel.scope.spec),
    )
    decision = ResourceGuard().check(
        snapshots["parent"],
        snapshots["current"],
        (FileChange("prompt.txt", "modified"),),
        dict(split="train", items=[]),
        ctx,
        candidate_values=comp["candidate_values"],
        reference_values=comp["reference_values"],
    )
    assert decision.accepted is (match == "failed_or_self")
    if match != "failed_or_self":
        assert decision.reason == "duplicate_instruction"
