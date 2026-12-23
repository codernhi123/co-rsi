"""Exercise structured arena grading with declared metrics."""

import pytest

from corsi.adapters.benchmark.binding import resolve_type
from corsi.adapters.benchmark.games.tetris import benchmark as tetris
from corsi.adapters.benchmark.games.werewolf import benchmark as werewolf
from corsi.contracts.benchmark import AdapterError, Task, validate_metrics


def test_tetris_scores_standings_and_rejects_invalid_game():
    prepared = tetris.Benchmark.prepare({}, None)
    metrics = prepared["conditions"]["metrics"]
    validate_metrics(metrics)
    task = Task(**prepared["tasks"][1])
    grader = tetris.Benchmark.create(prepared, None)
    standings = {lane: dict(rank=rank, survival_ticks=125) for rank, lane in enumerate(tetris.LANES, 1)}
    result = dict(
        status="completed",
        payload=dict(standings=standings),
        artifacts=[],
        elapsed=0.1,
        snapshot_id="snapshot",
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=0,
    )
    scores = grader.grade(task, result, timeout=1)["scores"]
    assert scores == {
        f"{lane}.{metric_id}": float(value) for lane, row in standings.items() for metric_id, value in row.items()
    }
    assert set(scores) == set(metrics)
    assert all(spec["failure_score"] == (7 if name.endswith(".rank") else 0) for name, spec in metrics.items())
    with pytest.raises(AdapterError, match="no standings"):
        grader.grade(task, dict(result, status="failed", payload=dict(standings=None)), timeout=1)


def test_werewolf_scores_each_lane_and_freezes_requested_cohorts():
    config = werewolf.Benchmark.resolve_config({"cohorts": 2}, base_dir=None)
    prepared = werewolf.Benchmark.prepare(config, None)
    metrics = prepared["conditions"]["metrics"]
    validate_metrics(metrics)
    assert [
        (task["split"], task["public_input"]["seed"], task["public_input"]["cohort"])
        for task in prepared["tasks"]
        if task["split"] != "test"
    ] == [("train", 17, 0), ("val", 101, 0), ("val", 102, 0)]
    task = Task(**prepared["tasks"][2])
    result = dict(
        status="completed",
        payload=dict(metrics=dict.fromkeys(metrics, 0.6)),
        artifacts=[],
        elapsed=0.1,
        snapshot_id="snapshot",
        task_id=task.task_id,
        content_id=task.content_id,
        repetition=0,
    )
    grader = werewolf.Benchmark.create(prepared, None)
    assert grader.grade(task, result, timeout=1) == dict(scores=dict.fromkeys(metrics, 0.6), artifacts=[])


@pytest.mark.parametrize(("variant", "fault_score", "seats"), [("team", 25, 4), ("self-play", 0, 1)])
def test_kitchen_grades_full_shifts_by_registered_variant(variant, fault_score, seats):
    benchmark = resolve_type({"use": "kitchen", "variant": variant})
    prepared = benchmark.prepare({}, None)
    assert sum(task["split"] == "test" for task in prepared["tasks"]) == seats
    grader = benchmark.create(prepared, None)
    task = Task(**prepared["tasks"][0])
    standings = {f"player_{seat}": dict(score=25, faults=0, completion=1) for seat in range(1, 5)}
    payload = dict(
        complete=True,
        reason="shift_complete",
        rules_version="local-kitchen-v2",
        duration_ticks=6300,
        standings=standings,
        lineup=variant,
    )
    output = dict(status="completed", payload=payload)
    assert grader.grade(task, output, timeout=1)["scores"]["team.score"] == 25
    other = "self-play" if variant == "team" else "team"
    missing = Task(
        task.task_id,
        task.content_id,
        task.split,
        {key: value for key, value in task.public_input.items() if key != "lineup"},
    )
    with pytest.raises(ValueError, match="tasks require an explicit lineup"):
        grader.grade(missing, output, timeout=1)
    missing_payload = {key: value for key, value in payload.items() if key != "lineup"}
    with pytest.raises(ValueError, match="results require an explicit lineup"):
        grader.grade(task, dict(output, payload=missing_payload), timeout=1)
    with pytest.raises(ValueError, match="different Kitchen lineup"):
        grader.grade(task, dict(output, payload=dict(payload, lineup=other)), timeout=1)
    mismatched = Task(task.task_id, task.content_id, task.split, dict(task.public_input, lineup=other))
    with pytest.raises(ValueError, match="different Kitchen lineup"):
        grader.grade(mismatched, dict(output, payload=dict(payload, lineup=other)), timeout=1)
    standings["player_2"]["faults"] = 1
    scores = grader.grade(task, output, timeout=1)["scores"]
    assert scores["team.score"] == fault_score
    assert scores["team.faults"] == 1
    payload["duration_ticks"] = 300
    with pytest.raises(ValueError, match="Practice fragments"):
        grader.grade(task, output, timeout=1)
