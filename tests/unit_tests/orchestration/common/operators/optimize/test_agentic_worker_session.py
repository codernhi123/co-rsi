# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Opt-in continuous Optimize behavior through the real supervised subprocess path."""

import os

import pytest

from corsi.adapters.worker.continuous_session.manager import read_json
from corsi.contracts.models import DiagnosisReport
from corsi.contracts.validation import InvalidOperatorOutput
from corsi.orchestration.operator.optimize.agentic_mutator import AgenticMutator
from tests.unit_tests.adapters.worker.candidate_workspace import candidate
from tests.unit_tests.adapters.worker.continuous_session.session_inputs import config, context, session_directory
from tests.unit_tests.adapters.worker.continuous_session.session_inputs import (
    fixture_import_path as fixture_import_path,
)


def test_config_normalization_and_existing_agent_cannot_bypass_driver(tmp_path):
    value = config(tmp_path)
    normalized = AgenticMutator.normalize_config(value, base_dir=tmp_path)
    assert normalized["session"]["history_policy"] == "best_effort"
    assert normalized["agent"]["backend"] == "command"
    assert normalized["agent"]["env"] == ["PYTHONPATH"]
    assert len(normalized["session"]["bundle_digest"]) == 64
    with pytest.raises(ValueError, match="cannot be bypassed"):
        AgenticMutator(**dict(value, agent=dict(backend="codex")))


def test_invalid_instruction_object_is_rejected_before_dispatch(tmp_path):
    obj = dict(kind="instruction", paths=["../outside.py"])
    with pytest.raises(ValueError, match="optimization_object"):
        AgenticMutator(**dict(config(tmp_path), optimization_object=obj))
    assert not (tmp_path / "conversation").exists()


def test_invalid_session_rejected_before_dispatch(tmp_path):
    overrides, error = dict(history_policy="full_required"), "full uncompressed"
    with pytest.raises(ValueError, match=error):
        AgenticMutator(**config(tmp_path, **overrides))
    assert not (tmp_path / "conversation").exists()


@pytest.mark.usefixtures("fixture_import_path")
@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_turns_resume_history_across_parent_change_and_rollback(tmp_path):
    store, parent, guard, scope = candidate(tmp_path)
    with store.edit(parent, guard) as view:
        view.write_bytes("main.py", b"def solve():\n    return 99\n")
        alternate = store.create_candidate(parent, view).snapshot
    mutator = AgenticMutator(**config(tmp_path))
    records = []
    selected_parents = (parent, alternate, parent)
    for index, selected in enumerate(selected_parents):
        turn_records = {}
        with store.edit(selected, guard) as view:
            mutator.optimize(
                view,
                DiagnosisReport(selected.snapshot_id, "Improve visible source"),
                context(scope, turn_records, f"attempt-{index}"),
            )
            assert view.read_bytes("main.py") == selected.files["main.py"].content + b"# edited by offline turn\n"
            assert view.read_bytes("reference.txt") == b"read-only"
        records.append(turn_records)
    checkpoint = read_json(session_directory(tmp_path) / "offline-native.json")
    history = checkpoint["history"]
    assert [entry["parent_snapshot"] for entry in history] == [selected.snapshot_id for selected in selected_parents]
    assert [entry["parent"] for entry in checkpoint["history"]] == [
        selected.files["main.py"].content.decode() for selected in selected_parents
    ]
    attempts = ["attempt-0", "attempt-1", "attempt-2"]
    assert [entry["attempt_id"] for entry in history] == attempts
    continuity = [row["session-continuity"] for row in records]
    assert len({row["native_session_id"] for row in continuity}) == 1
    assert [row["resumed"] for row in continuity] == [False, True, True]
    assert records[1]["session-continuity"]["history_evidence"] == dict(prior_turns=1)
    assert records[2]["session-continuity"]["history_evidence"] == dict(prior_turns=2)
    assert all(row["agentic-usage"]["complete"] is False for row in records)
    state = read_json(session_directory(tmp_path) / "session.json")
    assert state["sequence"] == 3 and state["status"] == "ready"
    assert state["attempts"] == attempts


@pytest.mark.usefixtures("fixture_import_path")
@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_outer_timeout_cannot_import_or_silently_resume(tmp_path):
    store, parent, guard, scope = candidate(tmp_path)
    mutator = AgenticMutator(**dict(config(tmp_path, "hang"), timeout=3))
    diagnosis = DiagnosisReport(parent.snapshot_id, "Improve")
    with store.edit(parent, guard) as view:
        with pytest.raises(InvalidOperatorOutput, match="did not finish successfully"):
            mutator.optimize(view, diagnosis, context(scope, {}, "attempt-0"))
        assert view.read_bytes("main.py") == parent.files["main.py"].content
    assert read_json(session_directory(tmp_path) / "session.json")["status"] == "blocked"
    checkpoint = session_directory(tmp_path) / "offline-native.json"
    assert checkpoint.is_file(), "The fixture must actually dispatch"
    history = checkpoint.read_bytes()
    with store.edit(parent, guard) as view:
        with pytest.raises(ValueError, match="uncertain"):
            mutator.optimize(view, diagnosis, context(scope, {}, "attempt-1"))
    assert checkpoint.read_bytes() == history


@pytest.mark.usefixtures("fixture_import_path")
@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_changed_mutator_configuration_cannot_reuse_conversation(tmp_path):
    change = dict(objective="A different optimization objective")
    store, parent, guard, scope = candidate(tmp_path)
    original = config(tmp_path)
    with store.edit(parent, guard) as view:
        AgenticMutator(**original).optimize(
            view, DiagnosisReport(parent.snapshot_id, "Improve"), context(scope, {}, "attempt-0")
        )
    changed = AgenticMutator(**dict(original, **change))
    with store.edit(parent, guard) as view:
        with pytest.raises(ValueError, match="different run or Agent"):
            changed.optimize(
                view,
                DiagnosisReport(parent.snapshot_id, "Improve"),
                context(scope, {}, "attempt-1"),
            )
    assert len(read_json(session_directory(tmp_path) / "offline-native.json")["history"]) == 1


@pytest.mark.usefixtures("fixture_import_path")
@pytest.mark.skipif(os.name != "posix", reason="Managed executor requires POSIX")
def test_scope_tampering_never_partially_imports(tmp_path):
    store, parent, guard, scope = candidate(tmp_path)
    with store.edit(parent, guard) as view:
        with pytest.raises(InvalidOperatorOutput, match="non-editable"):
            AgenticMutator(**config(tmp_path, "readonly")).optimize(
                view,
                DiagnosisReport(parent.snapshot_id, "Improve"),
                context(scope, {}, "attempt-0"),
            )
        assert view.read_bytes("main.py") == parent.files["main.py"].content
        assert view.read_bytes("reference.txt") == b"read-only"
    state = read_json(session_directory(tmp_path) / "session.json")
    assert state["last_turn"]["status"] == "failed"
    # Native process ended safely; rejection of its delivery is independent.
    assert state["status"] == "ready"


def test_session_scope_includes_run_stage_binding_and_revision(tmp_path):
    import dataclasses
    import json

    from corsi.adapters.worker.continuous_session.turn import session_location

    session = config(tmp_path)["session"]
    _, _, _, scope = candidate(tmp_path)
    ctx = context(scope, {}, "attempt-0")

    def location(run, stage, binding, revision, scope_key="object"):
        identity = json.dumps([run, stage, binding, revision])
        scoped = dataclasses.replace(ctx, config=dict(ctx.config, worker_session=identity))
        return session_location(session, scoped, scope_key)["directory"]

    base = location("run", "optimize", "optimize", 0)
    assert base == location("run", "optimize", "optimize", 0)
    assert len({
        base,
        location("another-run", "optimize", "optimize", 0),
        location("run", "diagnose", "optimize", 0),
        location("run", "optimize", "another-binding", 0),
        location("run", "optimize", "optimize", 1),
        location("run", "optimize", "optimize", 0, "another-object"),
    }) == 6
