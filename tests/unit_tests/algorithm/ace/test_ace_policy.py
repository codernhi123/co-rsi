# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Selection policy uses real ACE orchestration and scripted learning results."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from corsi.algorithm.ace import orchestrator
from corsi.algorithm.ace.config import normalize_ace

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "mode,scores,selected",
    [
        ("offline", [1, 0.2, 0.3], "root"),
        ("offline", [0, 1, 1], "v1"),
        ("online", [], "v2"),
    ],
)
def test_mode_selection_and_stream_mean(monkeypatch, mode, scores, selected):
    rt = Mock(
        spec=[
            "tasks",
            "config",
            "evaluate",
            "stop_reason",
            "load_record",
            "promote",
            "finish_selected",
            "import_round",
            "commit_round",
            "rounds",
        ]
    )
    rt.tasks = [
        SimpleNamespace(split="train"),
        SimpleNamespace(split="train"),
        SimpleNamespace(split="val"),
    ]
    rt.config = {"primary_metric": "score"}
    rt.import_round.return_value = (0, None)
    rt.rounds.side_effect = lambda method, start, *, limit: iter(range(start, limit))
    rt.stop_reason.return_value = None
    rt.evaluate.side_effect = [{"complete": True, "metrics": {"score": s}} for s in scores]
    rt.load_record.side_effect = [{"scores": [0.2, 0.4]}, {"scores": [0.9]}]
    step = Mock(side_effect=[("v1", [0.2, 0.4]), ("v2", [0.9])])
    monkeypatch.setattr(orchestrator, "_step", step)
    config = normalize_ace({"mode": mode, "eval_steps": 1, "batch_size": 1, "num_epochs": 1})
    orchestrator.ACEOrchestrator().run(SimpleNamespace(runtime=rt, root="root", config=config))
    assert step.call_args_list[1].args[-1] == "v1"
    rt.promote.assert_called_once_with(selected, key="ace:promotion")
    assert rt.finish_selected.call_args.args == ("stream_finished", [selected], selected)
    if mode == "online":
        rt.evaluate.assert_not_called()
        assert rt.finish_selected.call_args.kwargs["online_score"] == pytest.approx(0.5)
        assert rt.finish_selected.call_args.kwargs["online_tasks"] == 3
    else:
        assert rt.evaluate.call_count == 3


def test_offline_final_validation_after_unvalidated_update(monkeypatch):
    final_score, selected = 0.2, "root"
    rt = Mock(
        spec=[
            "tasks",
            "config",
            "evaluate",
            "stop_reason",
            "load_record",
            "promote",
            "finish_selected",
            "import_round",
            "commit_round",
            "rounds",
        ]
    )
    rt.tasks = [
        SimpleNamespace(split="train"),
        SimpleNamespace(split="train"),
        SimpleNamespace(split="val"),
    ]
    rt.config = {"primary_metric": "score"}
    rt.import_round.return_value = (0, None)
    rt.rounds.side_effect = lambda method, start, *, limit: iter(range(start, limit))
    rt.stop_reason.return_value = None
    rt.evaluate.side_effect = [{"complete": True, "metrics": {"score": s}} for s in (0.5, final_score)]
    rt.load_record.return_value = None
    monkeypatch.setattr(orchestrator, "_step", Mock(side_effect=[("v1", []), ("v2", [])]))
    config = normalize_ace({"mode": "offline", "eval_steps": 3, "batch_size": 1, "num_epochs": 1})
    orchestrator.ACEOrchestrator().run(SimpleNamespace(runtime=rt, root="root", config=config))
    assert [c.args for c in rt.evaluate.call_args_list] == [
        ("baseline", "root", "val"),
        ("ace:final-validation", "v2", "val"),
    ]
    rt.promote.assert_called_once_with(selected, key="ace:promotion")


def test_ace_stream_transfers_reflection_to_updates_and_selects():
    mode = "offline"
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Task:
        task_id: str
        split: str
        content_id: str
        public_input: dict

    runtime = Mock()
    root = "root"
    tasks = [Task(key, "train", f"original-{key}", {"prompt": f"Question {key}"}) for key in ("first", "second")]
    val = Task("val", "val", "validation", {"prompt": "Validate"})
    runtime.tasks = [*tasks, val]
    runtime.config = {"primary_metric": "score"}
    runtime.stop_reason.return_value = None
    runtime.rounds.side_effect = lambda method, start, *, limit: range(start, limit)
    runtime.import_round.return_value = (0, None)
    records = {}
    runtime.record.side_effect = records.__setitem__
    runtime.load_record.side_effect = records.get
    runtime.artifact.return_value = {"reflection": "Check inputs"}

    def train_report(task, score):
        return {
            "conditions": {"tasks": [(task.task_id, task.content_id)]},
            "items": [{"status": "graded", "scores": {"score": score}}],
        }

    original_reports = [train_report(task, 0) for task in tasks]
    retry_reports = [train_report(task, 1) for task in tasks]
    parents = [root, "curated-0"]
    diagnoses = [SimpleNamespace(parent_snapshot_id=parent) for parent in parents]
    results = []
    for step, (original, diagnosis) in enumerate(zip(original_reports, diagnoses, strict=False)):
        results.extend(
            [
                original,
                SimpleNamespace(parent_snapshot_id=parents[step]),
                diagnosis,
                {"snapshot_id": f"tallied-{step}"},
                SimpleNamespace(accepted=True),
                {"snapshot_id": f"curated-{step}"},
                SimpleNamespace(accepted=True),
            ]
        )
    runtime.call.side_effect = results
    baseline = {"complete": True, "metrics": {"score": 1}}
    below_baseline = {"complete": True, "metrics": {"score": 0}}
    runtime.evaluate.side_effect = (
        [baseline, retry_reports[0], below_baseline, retry_reports[1], below_baseline]
        if mode == "offline"
        else retry_reports
    )
    runtime.max_attempts = 2
    config = normalize_ace({"mode": mode, "eval_steps": 1})
    orchestrator.ACEOrchestrator().run(SimpleNamespace(runtime=runtime, root=root, config=config))

    ops = runtime.operators
    calls = runtime.call.call_args_list
    assert [entry.args[0] for entry in calls] == [
        ops.rollout,
        ops.diagnose,
        ops.diagnose,
        ops.optimize,
        ops.filter,
        ops.optimize,
        ops.filter,
    ] * 2
    retry_calls = [entry for entry in runtime.evaluate.call_args_list if entry.args[2] == "train"]
    assert len(retry_calls) == 2 and runtime.artifact.call_count == 2
    for step, (task, retry_call) in enumerate(zip(tasks, retry_calls, strict=False)):
        rollout, first, reflected, tally, tally_filter, curate, curate_filter = calls[step * 7 : step * 7 + 7]
        parent = parents[step]
        assert rollout.kwargs["stage_input"]["parent"] == parent
        first_key = f"attempt-{step}-reflection-0:diagnose"
        reflected_key = f"attempt-{step}-reflection-1:diagnose"
        assert [first.kwargs["key"], reflected.kwargs["key"]] == [first_key, reflected_key]
        artifact_call = runtime.artifact.call_args_list[step]
        assert artifact_call.args == (first_key, "ace-reflection")
        assert artifact_call.kwargs == {"required": True}
        retry_attempt = f"attempt-{step}-reflection-1"
        assert retry_call.args == (
            f"{retry_attempt}:train",
            parent,
            "train",
            retry_attempt,
            (task.task_id,),
        )
        overrides = retry_call.kwargs["tasks_override"]
        retry_task = overrides[step]
        assert (retry_task.task_id, retry_task.content_id) == (task.task_id, task.content_id)
        assert overrides[1 - step] is tasks[1 - step] and overrides[2] is val
        assert task.public_input == {"prompt": f"Question {task.task_id}"}
        assert retry_task.public_input == {
            "prompt": f"REFLECTION FROM THE PREVIOUS ATTEMPT:\nCheck inputs\nQuestion {task.task_id}"
        }
        initial_inputs = {item.task_id: item.public_input for item in tasks}
        retry_inputs = dict(initial_inputs, **{task.task_id: retry_task.public_input})
        for entry, report, inputs in (
            (first, original_reports[step], initial_inputs),
            (reflected, retry_reports[step], retry_inputs),
        ):
            stage = entry.kwargs["stage_input"]
            assert stage["parent"] == parent
            assert stage["report"] is report
            assert stage["inputs"] == {"train_inputs": inputs}
        for phase, update, check, update_parent, candidate in (
            ("tally", tally, tally_filter, parent, f"tallied-{step}"),
            ("curate", curate, curate_filter, f"tallied-{step}", f"curated-{step}"),
        ):
            stage = update.kwargs["stage_input"]
            assert stage["parent"] == update_parent and stage["inputs"] == {"operation": phase}
            assert stage["diagnosis"] is diagnoses[step]
            assert stage["diagnosis"].parent_snapshot_id == parent
            reflection = stage["artifacts"]["reflection"]
            assert (reflection.call_key, reflection.name) == (reflected_key, "ace-reflection")
            assert check.kwargs["stage_input"]["parent"] == update_parent
            assert check.kwargs["stage_input"]["mutation"]["snapshot_id"] == candidate

    selected = root if mode == "offline" else "curated-1"
    assert [entry.args[0] for entry in runtime.activate.call_args_list] == [
        "tallied-0",
        "curated-0",
        "tallied-1",
        "curated-1",
    ]
    assert [entry.args[2]["current"] for entry in runtime.commit_round.call_args_list] == [
        "curated-0",
        "curated-1",
    ]
    runtime.promote.assert_called_once_with(selected, key="ace:promotion")
    runtime.finish_selected.assert_called_once_with(
        "stream_finished",
        [selected],
        selected,
        ace_mode=mode,
        online_score=0 if mode == "online" else None,
        online_tasks=2 if mode == "online" else None,
    )
    assert [entry.args for entry in runtime.evaluate.call_args_list if entry.args[2] == "val"] == (
        [("baseline", root, "val"), ("ace:validation:0", "curated-0", "val"), ("ace:validation:1", "curated-1", "val")]
        if mode == "offline"
        else []
    )


def test_first_rollout_failure_is_recorded_before_stream_continues():
    from unittest.mock import call

    from corsi.contracts.validation import InvalidOperatorOutput

    runtime = Mock()
    runtime.config = {"primary_metric": "score"}
    runtime.tasks = [
        SimpleNamespace(task_id=key, split="train", public_input={"prompt": key}) for key in ("first", "second")
    ]
    runtime.stop_reason.return_value = None
    runtime.rounds.side_effect = lambda method, start, *, limit: range(start, limit)
    runtime.import_round.return_value = (0, None)
    records = {}
    runtime.record.side_effect = records.__setitem__
    runtime.load_record.side_effect = records.get
    runtime.call.side_effect = [
        InvalidOperatorOutput("Unusable initial rollout"),
        {"conditions": {"tasks": [("second", "second")]}, "items": [{"status": "graded", "scores": {"score": 1}}]},
        SimpleNamespace(parent_snapshot_id="root"),
        {"snapshot_id": None},
        {"snapshot_id": None},
    ]
    runtime.max_attempts = 2
    config = normalize_ace({"mode": "online"})
    orchestrator.ACEOrchestrator().run(SimpleNamespace(runtime=runtime, root="root", config=config))

    relevant = [entry for entry in runtime.method_calls if entry[0] in ("start", "fail", "record")]
    assert relevant[:4] == [
        call.start("attempt-0-reflection-0", parent="root"),
        call.fail("attempt-0-reflection-0", "Unusable initial rollout"),
        call.record("ace:step:0", {"current_version": "root", "original_scores": []}),
        call.start("attempt-1-reflection-0", parent="root"),
    ]
    first_round_calls = [
        entry
        for entry in runtime.call.call_args_list
        if entry.kwargs["stage_input"]["attempt"].startswith("attempt-0-")
    ]
    (failed_rollout,) = first_round_calls
    assert failed_rollout.args == (runtime.operators.rollout,)
    assert failed_rollout.kwargs["stage_input"]["attempt"] == "attempt-0-reflection-0"
    assert failed_rollout.kwargs["stage_input"]["parent"] == "root"
    resumed_rollout = runtime.call.call_args_list[1]
    assert resumed_rollout.args == (runtime.operators.rollout,)
    assert resumed_rollout.kwargs["stage_input"]["attempt"] == "attempt-1-reflection-0"
    assert resumed_rollout.kwargs["stage_input"]["parent"] == "root"
    assert "ace:original:0" not in records
    runtime.finish_selected.assert_called_once_with(
        "stream_finished",
        ["root"],
        "root",
        ace_mode="online",
        online_score=1,
        online_tasks=1,
    )
