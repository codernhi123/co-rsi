# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for C2 wire_dataclass registry, legacy context resume, ArtifactRef recursion, and RunState train reports."""

from __future__ import annotations

import json
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from corsi.contracts.interfaces import StatePermissionError
from corsi.contracts.models import ArtifactRef, EditTask, FilterInput, OperatorContext, ScopeSpec
from corsi.contracts.wire import resolve_wire_dataclass, wire_dataclass
from corsi.kernel.state.journal import Journal
from corsi.kernel.state.run_state import RunState
from corsi.kernel.state.state_service import StateService, WorkerStateView
from corsi.orchestration.capabilities import resolve_artifact_value
from corsi.orchestration.engine.call_records import _extract_artifact_refs
from corsi.substrate.execution.supervisor import decode, encode
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


@wire_dataclass
@dataclass(frozen=True)
class _SampleWireRequest:
    mode: str
    payload: tuple[str, ...] = ()
    ref: ArtifactRef | None = None


def test_wire_dataclass_roundtrip_and_frozen_guard() -> None:
    assert resolve_wire_dataclass("_SampleWireRequest") is _SampleWireRequest
    req = _SampleWireRequest(mode="route", payload=("a", "b"))
    assert decode(encode(req)) == req

    with pytest.raises(TypeError, match="frozen"):

        @wire_dataclass
        @dataclass
        class _MutableBad:
            value: int


@pytest.mark.parametrize(
    "legacy_type",
    ["DiagnoseContext", "OptimizeContext", "FilterContext", "GateContext", "ExperienceContext"],
)
def test_supervisor_decode_normalizes_legacy_context_types(legacy_type: str) -> None:
    payload = {
        "$type": legacy_type,
        "fields": {
            "call_id": "legacy-call",
            "config": {"$map": [["step", 3]]},
            "inputs": {"$map": [["foo", "bar"]]},
            "experiences": {"$tuple": []},
            "history": {"$tuple": []},
            "history_query": None,
            "model": None,
            "ask": None,
            "scope": None,
        },
    }
    decoded = decode(payload)
    assert type(decoded) is OperatorContext
    assert decoded.call_id == "legacy-call"
    assert dict(decoded.config) == {"step": 3}
    assert not hasattr(decoded, "inputs")


def test_supervisor_decode_drops_retired_extra_and_inputs_fields() -> None:
    from corsi.contracts.models import OpSpec, SelectInput

    ctx_payload = {
        "$type": "OperatorContext",
        "fields": {
            "call_id": "pre-c7",
            "config": {"$map": []},
            "inputs": {"$map": [["legacy", 1]]},
        },
    }
    ctx_decoded = decode(ctx_payload)
    assert type(ctx_decoded) is OperatorContext
    assert not hasattr(ctx_decoded, "inputs")

    sel_payload = {
        "$type": "SelectInput",
        "fields": {"step": 2, "extra": {"$map": [["k", "v"]]}},
    }
    sel_decoded = decode(sel_payload)
    assert type(sel_decoded) is SelectInput
    assert sel_decoded.step == 2
    assert not hasattr(sel_decoded, "extra")

    op_payload = {
        "$type": "OpSpec",
        "fields": {"key": "k", "operator": None, "request": None, "extra_inputs": {"$map": []}},
    }
    op_decoded = decode(op_payload)
    assert type(op_decoded) is OpSpec
    assert not hasattr(op_decoded, "extra_inputs")


def test_recursive_artifact_ref_extraction_and_resolution(tmp_path) -> None:
    ref = ArtifactRef("step1:diag", "manifest")
    req = _SampleWireRequest(mode="verify", ref=ref)
    assert _extract_artifact_refs(req) == {"ref": ref}

    art_dir = tmp_path / "artifacts"
    art_dir.mkdir()
    body = json.dumps({"paths": ["a.py"]}).encode("utf-8")
    (art_dir / "manifest.json").write_bytes(body)
    import hashlib

    digest = hashlib.sha256(body).hexdigest()

    class _FakeArchive:
        directory = tmp_path

        @staticmethod
        def get(key: str):
            if key == "step1:diag:artifacts:0":
                return {"event": {"artifacts": [{"path": "artifacts/manifest.json", "sha256": digest}]}}
            return None

    class _FakeJournal:
        @staticmethod
        def get(key: str):
            if key == "step1:diag":
                return {"status": "completed"}
            return None

    kernel = SimpleNamespace(archive=_FakeArchive(), journal=_FakeJournal(), config={"max_retries": 0})
    resolved = resolve_artifact_value(kernel, "step1:gate", req)
    assert isinstance(resolved, _SampleWireRequest)
    assert resolved.ref == {"paths": ["a.py"]}


def test_standard_envelopes_expose_new_typed_fields() -> None:
    task = EditTask(instruction="fix", shared_workspace={"path": "/tmp/ws"}, evolution_tree={"rev": 1})
    updated = task.with_feedback("retry")
    assert updated.shared_workspace == {"path": "/tmp/ws"}
    assert updated.evolution_tree == {"rev": 1}
    flt = FilterInput(
        parent=None,
        candidate=None,
        diff=(),
        candidate_report={"metrics": {"score": 1.0}},
        comparison_snapshot_ids=("s1",),
        declared_paths=("a.py",),
    )
    assert flt.comparison_snapshot_ids == ("s1",)
    assert flt.declared_paths == ("a.py",)


def test_run_state_and_worker_state_view_train_reports(tmp_path) -> None:
    from corsi.kernel.evaluation.evaluation_records import _evaluation_token
    from corsi.substrate.storage.archive import Archive

    archive = Archive(tmp_path / "run", "r1")
    journal = Journal(archive)
    scope = ScopeGuard(ScopeSpec(editable_globs=("*.py",)))
    snapshots = SnapshotStore(tmp_path / "snaps", FileRules(lambda _: True, "test"))
    state = RunState(archive=archive, journal=journal, snapshots=snapshots, scope=scope)

    train_dir = archive.directory / "evaluations" / _evaluation_token("r1", "ev-train")
    train_dir.mkdir(parents=True)
    (train_dir / "1.json").write_text(
        json.dumps(
            {
                "evaluation_id": "ev-train",
                "report": {
                    "evaluation_id": "ev-train",
                    "snapshot_id": "snap-1",
                    "split": "train",
                    "complete": True,
                    "metrics": {"score": 0.75},
                    "items": [{"task_id": "t1", "scores": {"score": 0.75}}],
                },
            }
        ),
        encoding="utf-8",
    )
    val_dir = archive.directory / "evaluations" / _evaluation_token("r1", "ev-val")
    val_dir.mkdir(parents=True)
    (val_dir / "2.json").write_text(
        json.dumps(
            {
                "evaluation_id": "ev-val",
                "report": {
                    "evaluation_id": "ev-val",
                    "snapshot_id": "snap-1",
                    "split": "val",
                    "complete": True,
                    "metrics": {"score": 0.99},
                    "items": [],
                },
            }
        ),
        encoding="utf-8",
    )

    view = state.view_for("diagnose")
    evals = view.train_evaluations(snapshot_id="snap-1")
    assert len(evals) == 1
    assert evals[0]["evaluation_id"] == "ev-train"
    assert view.train_report("ev-train")["metrics"]["score"] == 0.75
    with pytest.raises(StatePermissionError):
        view.train_report("ev-val")

    # Test mailbox roundtrip via StateService + WorkerStateView
    import threading
    import time

    exec_dir = tmp_path / "exec"
    exec_dir.mkdir()
    service = StateService(state, "diagnose")
    stop = threading.Event()

    def _serve() -> None:
        while not stop.is_set():
            service(exec_dir)
            time.sleep(0.005)

    worker_thread = threading.Thread(target=_serve, daemon=True)
    worker_thread.start()
    try:
        worker_view = WorkerStateView(exec_dir, time.time() + 5.0)
        assert worker_view.train_evaluations("snap-1")[0]["evaluation_id"] == "ev-train"
        assert worker_view.train_report("ev-train")["metrics"]["score"] == 0.75
        with pytest.raises(StatePermissionError):
            worker_view.train_report("ev-val")
    finally:
        stop.set()
        worker_thread.join(timeout=2.0)


def test_to_plain_data_handles_candidate_record_mapping_proxy() -> None:
    from corsi.contracts.models import CandidateRecord, to_plain_data

    rec = CandidateRecord(
        snapshot_id="s1",
        base_snapshot_id="s0",
        origin_parent_id="s0",
        step_key="attempt-0",
        tier="retained",
        outcome="promoted",
        train_metrics={"score": 0.9},
        train_task_scores={"t1": 1.0},
    )
    plain = to_plain_data(rec)
    assert type(plain) is dict
    assert type(plain["train_metrics"]) is dict
    assert type(plain["train_task_scores"]) is dict
    encoded = json.dumps(plain)
    assert '"score": 0.9' in encoded


def test_diagnosis_report_coevolution_handoff_wire_roundtrip() -> None:
    from corsi.contracts.models import DiagnosisReport

    plain = DiagnosisReport("p0", "summary")
    assert plain.coevolution_handoff is None
    assert decode(encode(plain)) == plain

    with_handoff = DiagnosisReport("p0", "summary", coevolution_handoff={"phase": "artifact"})
    roundtripped = decode(encode(with_handoff))
    assert roundtripped.coevolution_handoff == {"phase": "artifact"}


def test_prepare_edit_returns_resolved_request(tmp_path) -> None:
    import hashlib

    from corsi.orchestration.engine.edit import _prepare_edit
    from corsi.substrate.storage.archive import Archive

    archive = Archive(tmp_path / "run", "r1")
    journal = Journal(archive)
    body = json.dumps({"note": "resolved"}).encode("utf-8")
    art_dir = archive.directory / "artifacts"
    art_dir.mkdir(parents=True)
    (art_dir / "plan.json").write_bytes(body)
    digest = hashlib.sha256(body).hexdigest()
    journal.put("step0:diag", {"status": "completed"})
    journal.event(
        "step0:diag:artifacts:0",
        "runtime_recorded",
        artifacts=[{"path": "artifacts/plan.json", "sha256": digest}],
        metadata={"in_process": True, "call_id": "step0:diag"},
    )

    from corsi.contracts.models import FileState
    from corsi.substrate.storage.snapshot_store import build_snapshot

    scope = ScopeGuard(ScopeSpec(editable_globs=("solver.py",)))
    snapshots = SnapshotStore(tmp_path / "snaps", FileRules(lambda _: True, "test"))
    root = snapshots.save(build_snapshot({"solver.py": FileState(b"x = 1\n")}))
    state = RunState(archive=archive, journal=journal, snapshots=snapshots, scope=scope)
    kernel = SimpleNamespace(
        archive=archive,
        journal=journal,
        snapshots=snapshots,
        scope=scope,
        run_state=state,
        config={"max_retries": 0, "primary_metric": "score"},
        operators={"optimize": {"config": {}}},
        hooks=SimpleNamespace(resolve_timeout=lambda *_a, **_kw: 30.0),
    )
    req = _SampleWireRequest(mode="edit", ref=ArtifactRef("step0:diag", "plan"))
    prep = _prepare_edit(
        kernel,
        "attempt-0:optimize",
        root.snapshot_id,
        SimpleNamespace(execution_mode="in_process"),
        request=req,
        scope_override=None,
        slot="optimize",
        config_override=None,
    )
    assert isinstance(prep.request, _SampleWireRequest)
    assert prep.request.ref == {"note": "resolved"}


def test_review_fixes_regression_contracts(tmp_path) -> None:
    import asyncio
    from types import MappingProxyType

    from corsi.adapters.worker.agentic.cli import NATIVE_TOOL_BACKENDS
    from corsi.contracts.models import DiagnosisReport, FileState
    from corsi.contracts.wire import _LAZY_WIRE_MODULES, register_wire_dataclass, resolve_wire_dataclass
    from corsi.kernel.dispatch.worker_model import AgentClientAdapter
    from corsi.orchestration.operator._agent_workspace import _select_execution_route
    from corsi.substrate.storage.archive import Archive
    from corsi.substrate.storage.snapshot_store import build_snapshot

    # 1. Empty built-in lazy wire map & class-type guard
    assert _LAZY_WIRE_MODULES == {}
    assert resolve_wire_dataclass("NonExistentWireType") is None
    with pytest.raises(TypeError, match="dataclass type"):
        register_wire_dataclass(DiagnosisReport("p", "s"))  # type: ignore[arg-type]

    # 2. PrivateArtifactAgent UID forces cli route even when ctx.agent is present
    owner = SimpleNamespace(private_uid=12345)
    route, _ = _select_execution_route(
        owner,
        {"sandbox": {"profile": "process"}, "session": None, "agent": {"backend": "jiuwenswarm_isolated", "command": ""}},
        SimpleNamespace(agent=object()),
    )
    assert route == "cli"

    # 3. NATIVE_TOOL_BACKENDS matches native_arguments() supported backends
    assert NATIVE_TOOL_BACKENDS == frozenset(("workswarm", "codex", "pi", "jiuwenswarm_isolated"))

    # 4. AgentClientAdapter.edit() rejects invalid paths before mutating workspace when scope is None
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_bytes(b"old\n")

    class _BadClient:
        async def invoke(self, **_kw):
            return {"files": {"a.py": b"new\n", "../escape.py": b"evil\n"}}

    adapter = AgentClientAdapter(_BadClient())
    with pytest.raises(ValueError, match="Invalid relative"):
        adapter.edit(ws, "edit")
    assert (ws / "a.py").read_bytes() == b"old\n"
    assert not (tmp_path / "escape.py").exists()

    # 5. AgenticMutator subclasses accept coevolution_handoff kwarg
    # (covered in test_agentic_mutator_subclasses_accept_coevolution_handoff)

    # 6. ScopedRuntime imports engine helpers cleanly and train_report sanitizes grade diagnostics
    from corsi.orchestration.engine.scoped import ScopedRuntime

    assert hasattr(ScopedRuntime, "map_ops") and hasattr(ScopedRuntime, "_op_spec_steps")
    from corsi.kernel.evaluation.evaluation_records import _evaluation_token

    archive = Archive(tmp_path / "run_s05", "r1")
    journal = Journal(archive)
    ev_dir = archive.directory / "evaluations" / _evaluation_token("r1", "ev-priv")
    ev_dir.mkdir(parents=True)
    (ev_dir / "1.json").write_text(
        json.dumps(
            {
                "evaluation_id": "ev-priv",
                "report": {
                    "evaluation_id": "ev-priv",
                    "snapshot_id": "snap-1",
                    "split": "train",
                    "complete": True,
                    "metrics": {"score": 0.5},
                    "items": [
                        {
                            "task_id": "t1",
                            "failed_stage": "grade",
                            "reason": "SECRET_ANSWER_LEAK",
                            "calls": [{"stage": "execute"}, {"stage": "grade", "secret": True}],
                            "public_feedback": {"hint": "ok", "execution_artifacts": ["priv.json"]},
                        }
                    ],
                },
            }
        ),
        encoding="utf-8",
    )
    scope = ScopeGuard(ScopeSpec(editable_globs=("solver.py",)))
    snapshots = SnapshotStore(tmp_path / "snaps_s05", FileRules(lambda _: True, "test"))
    snapshots.save(build_snapshot({"solver.py": FileState(b"x = 1\n")}))
    state = RunState(archive=archive, journal=journal, snapshots=snapshots, scope=scope)
    sanitized = state.train_report("ev-priv")
    assert sanitized is not None
    item = sanitized["items"][0]
    assert "SECRET_ANSWER_LEAK" not in item["reason"]
    assert item["calls"] == [{"stage": "execute"}]
    assert "execution_artifacts" not in item["public_feedback"]

    # 7. resolve_artifact_value resolves MappingProxyType entries
    from corsi.orchestration.capabilities import resolve_artifact_value

    proxy = MappingProxyType({"k": {"nested": 1}})
    resolved_proxy = resolve_artifact_value(SimpleNamespace(), "c", proxy)
    assert type(resolved_proxy) is MappingProxyType
    assert dict(resolved_proxy) == {"k": {"nested": 1}}
    assert asyncio.iscoroutinefunction(_BadClient.invoke)


@pytest.mark.parametrize(
    ("module_path", "class_name"),
    [
        ("corsi.orchestration.operator.optimize.artifact", "ArtifactAgent"),
        ("corsi.orchestration.operator.optimize.artifact_single", "_Role"),
        ("corsi.orchestration.operator.optimize.private_artifact", "PrivateArtifactAgent"),
    ],
)
def test_agentic_mutator_subclasses_accept_coevolution_handoff(module_path: str, class_name: str) -> None:
    import importlib
    import inspect

    cls = getattr(importlib.import_module(module_path), class_name)
    params = inspect.signature(cls.optimize).parameters
    assert "coevolution_handoff" in params
    assert "stage_notes" in params
