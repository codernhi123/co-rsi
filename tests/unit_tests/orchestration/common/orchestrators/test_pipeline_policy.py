# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Parent eligibility, backpressure and candidate-level evaluation capacity."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from corsi.orchestration.orchestrator.pipeline import PipelineOrchestrator, normalize_config


def test_pipeline_is_registered_as_an_independent_orchestrator():
    from corsi.orchestration.assembly import assemble

    binding = assemble("pipeline", normalize_config({}))
    assert isinstance(binding.algorithm, PipelineOrchestrator)
    assert binding.config["max_pending_candidates"] == 2


@pytest.mark.parametrize(
    "config",
    [
        dict(evaluation_workers=0),
        dict(max_pending_candidates=0),
        dict(receipt_directory="relative"),
        dict(evaluation_workers=True),
        dict(generation_workers=True),
        dict(generation_workers=4),
        dict(max_deliveries=0),
        dict(evolution_summary="yes"),
    ],
)
def test_invalid_pipeline_capacity_or_receipt_path_is_rejected(config):
    with pytest.raises(ValueError):
        normalize_config(config)


def test_unvalidated_selection_is_rejected_before_rollout_or_parent_registration():
    rt = Mock()
    rt.context.return_value = None
    rt.terminal.return_value = dict(status="failed")
    pipeline = PipelineOrchestrator()
    pipeline.receipt_directory = None
    state = dict(
        versions=["verified"],
        history=[],
        jobs={
            "attempt-0": dict(phase="select", eligible=("verified",)),
        },
    )
    pipeline._advance(rt, state, "attempt-0", SimpleNamespace(parent_id="still-evaluating"))
    rt.register_parent.assert_not_called()
    rt.rollout_input.assert_not_called()
    rt.fail.assert_called_once()
    assert state["versions"] == ["verified"]
    assert state["jobs"] == {}


def test_candidate_evaluation_limit_does_not_prevent_generation():
    rt = Mock()
    rt.operator_spec.side_effect = lambda slot: "optimizer" if slot == "optimize" else slot
    diagnosis = SimpleNamespace(summary="improve")
    state = dict(
        jobs={
            "attempt-0": dict(phase="evaluation", candidate="first"),
            "attempt-1": dict(phase="evaluation", candidate="queued"),
            "attempt-2": dict(phase="optimize", parent="verified", diagnosis=diagnosis, history=(), extra={}),
        }
    )
    handles = {}
    PipelineOrchestrator._dispatch(rt, state, handles, 1)
    assert set(handles) == {"attempt-0", "attempt-2"}
    rt.submit_evaluation.assert_called_once_with("attempt-0:candidate-val", "first", "val", attempt="attempt-0")
    rt.submit_edit.assert_called_once_with(
        "attempt-2:optimize",
        "verified",
        "optimizer",
        request=diagnosis,
        origin_parent_id="verified",
        slot="optimize",
    )


def test_rejected_candidate_never_enters_parent_pool():
    rt = Mock()
    rt.terminal.return_value = dict(
        status="rejected_gate", parent=dict(snapshot_id="parent"), candidate=dict(snapshot_id="rejected")
    )
    pipeline = PipelineOrchestrator()
    pipeline.receipt_directory = None
    state = dict(versions=["parent"], history=[], jobs={"attempt-0": {}})
    pipeline._settle(rt, state, "attempt-0")
    assert state["versions"] == ["parent"]
    assert state["history"][0].candidate_id == "rejected"
    rt.publish_attempt_receipt.assert_called_once_with("attempt-0", directory=None)


def test_four_producers_refill_while_arbitrary_evaluations_queue_and_reserve_delivery_quota():
    config = normalize_config(dict(generation_workers=4, max_pending_candidates=None, max_deliveries=100))
    state = dict(next=80, delivered=75, stop=None, jobs={f"attempt-{i}": dict(phase="evaluation") for i in range(75)})
    assert PipelineOrchestrator._can_admit(state, 1000, config)
    for i in range(4):
        assert PipelineOrchestrator._can_admit(state, 1000, config)
        state["jobs"][f"new-{i}"] = dict(phase="diagnose")
    assert not PipelineOrchestrator._can_admit(state, 1000, config)
    state["jobs"]["new-0"]["phase"] = "filter"
    state["delivered"] += 1
    assert PipelineOrchestrator._can_admit(state, 1000, config)
    state.update(delivered=99, jobs={})
    assert PipelineOrchestrator._can_admit(state, 1000, config)
    state["jobs"]["last"] = dict(phase="optimize")
    assert not PipelineOrchestrator._can_admit(state, 1000, config)
    del state["jobs"]["last"]  # A failed generation frees the reserved slot.
    assert PipelineOrchestrator._can_admit(state, 1000, config)
    state["delivered"] = 100
    assert not PipelineOrchestrator._can_admit(state, 1000, config)


def test_summary_tracks_pending_direction_and_finished_state_without_private_results():
    state = dict(
        delivered=1,
        versions=["root"],
        nodes={
            "attempt-0": dict(
                attempt_id="attempt-0",
                direction="Direction: gather in parallel",
                implementation=[dict(path="solver.py", kind="modified")],
                private_score=42,
            ),
            "attempt-1": dict(
                attempt_id="attempt-1",
                phase="finished",
                status="rejected_gate",
                result_available=True,
                private_reason="reference_answer=42",
            ),
        },
        jobs={"attempt-0": dict(phase="evaluation", parent="root", candidate="pending")},
    )
    result = PipelineOrchestrator._summary(state, 7)
    assert result["attempts"][0]["direction"] == "Direction: gather in parallel"
    assert result["attempts"][0]["result_available"] is False
    assert result["attempts"][1]["result_available"] is True
    assert result["validated_parents"] == ["root"]
    assert "private_score" not in str(result) and "reference_answer" not in str(result)


def test_frozen_delivery_counts_before_gate_and_records_bounded_implementation():
    from corsi.contracts.models import FileChange

    rt = Mock()
    rt.artifact.return_value = dict(implementation="Replaced the gather staging; kept Cube routing")
    rt.state.diff.return_value = SimpleNamespace(files=tuple(FileChange(f"file-{i}.py", "modified") for i in range(20)))
    state = dict(
        delivered=99,
        nodes={"attempt-100": {}},
        jobs={"attempt-100": dict(phase="optimize", parent="root", report={}, history=())},
    )
    PipelineOrchestrator()._advance(
        rt,
        state,
        "attempt-100",
        (SimpleNamespace(snapshot_id="frozen"), SimpleNamespace(tool_artifacts=())),
    )
    assert state["delivered"] == 100
    assert state["jobs"]["attempt-100"]["phase"] == "filter"
    node = state["nodes"]["attempt-100"]
    assert node["delivery_number"] == 100 and node["changed_file_count"] == 20
    assert len(node["implementation"]) == 12
    assert node["implementation_summary"].startswith("Replaced the gather")
    state["jobs"]["attempt-100"]["eligible"] = ("root",)
    PipelineOrchestrator()._advance(rt, state, "attempt-100", SimpleNamespace(accepted=True))
    queued = state["jobs"]["attempt-100"]
    assert queued["phase"] == "evaluation"
    assert not {"report", "history", "eligible"} & queued.keys()


def test_live_public_summary_refreshes_without_opening_private_run_directory(tmp_path, monkeypatch):
    import json
    import tempfile
    from pathlib import Path

    from corsi.orchestration.runtime import OrchestrationRuntime

    private = tmp_path / "run"
    private.mkdir(mode=0o700)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    runtime = SimpleNamespace(
        run_id="test-summary", _kernel=SimpleNamespace(archive=SimpleNamespace(directory=private))
    )
    first = OrchestrationRuntime.publish_evolution_summary(runtime, dict(revision=1, attempts=[]))
    second = OrchestrationRuntime.publish_evolution_summary(runtime, dict(revision=2, attempts=[dict(phase="gate")]))
    assert first == second
    assert Path(second).parent != private
    assert json.loads(Path(second).read_text())["revision"] == 2
    assert Path(second).read_bytes() == (private / "evolution-summary.json").read_bytes()


def test_receipt_is_delivered_to_script_directory_and_can_be_reprojected(tmp_path):
    import json

    from corsi.orchestration.runtime import OrchestrationRuntime

    event = dict(
        status="rejected_gate",
        reason="private Validation reference_answer=42",
        parent=dict(snapshot_id="parent"),
        candidate=dict(snapshot_id="child"),
        evaluation_refs=[dict(evaluation_id="val")],
    )
    runtime = SimpleNamespace(
        _kernel=SimpleNamespace(archive=SimpleNamespace(directory=tmp_path / "run"), journal={}),
        run_id="run-id",
        terminal=lambda attempt: event,
        record=lambda key, value: value,
    )
    (tmp_path / "run").mkdir()
    scripts = tmp_path / "script"
    OrchestrationRuntime.publish_attempt_receipt(runtime, "attempt-0", directory=str(scripts))
    local = tmp_path / "run/receipts/attempt-0.json"
    remote = scripts / "run-id/attempt-0.json"
    assert local.read_bytes() == remote.read_bytes()
    assert remote.with_suffix(".ready").exists()
    assert json.loads(remote.read_text())["evaluation_refs"] == [dict(evaluation_id="val")]
    assert json.loads(remote.read_text())["reason"] == "rejected_gate"
    assert "reference_answer" not in remote.read_text()
    remote.unlink()
    OrchestrationRuntime.publish_attempt_receipt(runtime, "attempt-0", directory=str(scripts))
    assert local.read_bytes() == remote.read_bytes()
    with pytest.raises(ValueError, match="Invalid receipt"):
        OrchestrationRuntime.publish_attempt_receipt(runtime, "../bad")
