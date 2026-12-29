# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Regression tests for wire codecs, RoleStateView redaction, insight validation, and slot_state."""

from __future__ import annotations

import enum
from dataclasses import dataclass
from pathlib import Path

import pytest

from corsi.contracts.interfaces import InvalidInsightError
from corsi.contracts.models import DecisionSummary, ScopeSpec, Stage
from corsi.contracts.wire import wire_dataclass
from corsi.kernel.state.journal import Journal
from corsi.kernel.state.run_state import RunState, _validate_insight_summary
from corsi.kernel.state.state_service import StateService
from corsi.substrate.execution.supervisor import decode, encode
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.scope_guard import ScopeGuard
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


class _DemoMode(enum.Enum):
    FAST = "fast"


@wire_dataclass
@dataclass(frozen=True)
class _DemoWirePayload:
    tags: frozenset[str]
    items: tuple[int, ...]
    location: Path


def test_wire_codec_supports_sets_path_enum_and_dataclass_type():
    payload = _DemoWirePayload(
        tags=frozenset({"b", "a"}),
        items=(1, 2),
        location=Path("/tmp/demo"),
    )
    decoded = decode(encode(payload))
    assert decoded == payload
    assert decode(encode({3, 1, 2})) == {1, 2, 3}
    assert decode(encode(Stage.OPTIMIZE)) is Stage.OPTIMIZE
    with pytest.raises(ValueError, match="Unsupported enum module"):
        decode(encode(_DemoMode.FAST))
    # Dataclass classes themselves are not treated as instances.
    assert encode(_DemoWirePayload) is _DemoWirePayload


def _state_with_gate_decision(tmp_path: Path) -> RunState:
    run_dir = tmp_path / "run"
    snapshots = SnapshotStore(run_dir, FileRules(lambda _: True, "test"), run_id="r1")
    archive = Archive(run_dir, "r1", snapshots={"r1": snapshots})
    journal = Journal(archive)
    scope = ScopeGuard(ScopeSpec(("**",)))
    state = RunState(archive=archive, journal=journal, snapshots=snapshots, scope=scope)
    state.register_root("root")
    state.record_scratch(
        "s1",
        "cand",
        base_snapshot_id="root",
        origin_parent_id="root",
        step_key="s1",
    )
    state.attach_gate_decision(
        "g1",
        "cand",
        DecisionSummary(slot="gate", accepted=True, action="accept", reason="val=0.92 delta=+0.15"),
    )
    return state


def test_role_state_view_redacts_gate_summary_reason_for_non_val_roles(tmp_path: Path):
    state = _state_with_gate_decision(tmp_path)
    assert state.view_for("gate").record("cand").gate_summary.reason == "val=0.92 delta=+0.15"
    assert state.view_for("select").record("cand").gate_summary.reason == "val=0.92 delta=+0.15"
    assert state.view_for("orchestrator").record("cand").gate_summary.reason == "val=0.92 delta=+0.15"


@pytest.mark.parametrize("role", ["diagnose", "optimize", "filter", "distiller"])
def test_role_state_view_redacts_gate_summary_reason_for_role(tmp_path: Path, role: str):
    state = _state_with_gate_decision(tmp_path)
    projected = state.view_for(role).record("cand")
    assert projected.gate_summary is not None
    assert projected.gate_summary.accepted is True
    assert projected.gate_summary.reason == ""
    listed = state.view_for(role).records()
    cand_row = next(r for r in listed if r.snapshot_id == "cand")
    assert cand_row.gate_summary.reason == ""


def test_insight_summary_rejects_embedded_json_objects():
    assert _validate_insight_summary("Keep prompts concise and avoid guessing.") == (
        "Keep prompts concise and avoid guessing."
    )
    with pytest.raises(InvalidInsightError):
        _validate_insight_summary('Summary {"val_score": 0.9, "delta": 0.1}')
    with pytest.raises(InvalidInsightError):
        _validate_insight_summary("```json\n{\"a\": 1}\n```")


def test_slot_state_round_trips_wire_dataclasses_on_replay(tmp_path: Path):
    run_dir = tmp_path / "run"
    snapshots = SnapshotStore(run_dir, FileRules(lambda _: True, "test"), run_id="r2")
    archive = Archive(run_dir, "r2", snapshots={"r2": snapshots})
    journal = Journal(archive)
    scope = ScopeGuard(ScopeSpec(("**",)))
    state = RunState(archive=archive, journal=journal, snapshots=snapshots, scope=scope)
    cursor = _DemoWirePayload(tags=frozenset({"x"}), items=(4, 5), location=Path("rel/path"))
    state.save_slot_state("router", "c1", cursor, revision=2)

    reloaded = RunState(archive=archive, journal=Journal(archive), snapshots=snapshots, scope=scope)
    assert reloaded.load_slot_state("router", revision=2) == cursor


def test_state_service_rejects_symlink_request(tmp_path: Path):
    run_dir = tmp_path / "run"
    snapshots = SnapshotStore(run_dir, FileRules(lambda _: True, "test"), run_id="r3")
    archive = Archive(run_dir, "r3", snapshots={"r3": snapshots})
    journal = Journal(archive)
    scope = ScopeGuard(ScopeSpec(("**",)))
    state = RunState(archive=archive, journal=journal, snapshots=snapshots, scope=scope)
    state.register_root("root")

    exec_dir = tmp_path / "exec"
    state_dir = exec_dir / "state"
    state_dir.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text('{"op": "record", "args": {"snapshot_id": "root"}}', encoding="utf-8")
    (state_dir / "0001.request.json").symlink_to(outside)

    service = StateService(state, "diagnose")
    with pytest.raises(ValueError):
        service(exec_dir)


def test_extended_readonly_roles_auto_default_when_omitted():
    from corsi.orchestration.registry import algorithm_default_readonly_roles

    harness2_roles = algorithm_default_readonly_roles("harness2")
    assert {"composer", "blind_selector", "reflector", "consolidator"} <= set(harness2_roles)
    autosaddler_roles = algorithm_default_readonly_roles("autosaddler")
    assert {"evolver", "reflector"} <= set(autosaddler_roles)
