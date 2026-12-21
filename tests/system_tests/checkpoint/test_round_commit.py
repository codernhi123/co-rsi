# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Resume each algorithm from a published checkpoint after moving its source."""

import json
from collections import Counter

import pytest

from corsi.checkpoint import branch, catalog
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.runtime import OrchestrationRuntime
from corsi.substrate.reporting import read_report
from tests.unit_tests.cli.commands import contents
from tests.unit_tests.library.algorithms.rrsi.rrsi_recipe import recipe as rrsi_recipe

pytestmark = pytest.mark.replay_e2e

INSTRUCTION = "prompts/system.md"


def interrupt_rrsi_round(resolved, directory, tmp_path):
    worker_log = tmp_path / "worker.jsonl"
    target_log = directory / "target-calls.jsonl"
    first_key = "rrsi:attempt-0:outcome"
    second_key = "rrsi:attempt-1:outcome"
    decision_key = "rrsi:round-0:decision"

    class Interrupted(BaseException):
        pass

    def interrupt_at(run, point):
        def stop(boundary):
            if boundary == point:
                raise Interrupted(point)

        run._kernel.checkpoint = stop
        with pytest.raises(Interrupted, match=point):
            run.run()

    with create_run(resolved, run_dir=directory) as run:
        interrupt_at(run, "rrsi:candidate:saved")
        journal = run._kernel.journal
        first = journal.get(first_key)
        assert first["attempt_id"] == "attempt-0"
        assert journal.get(second_key) is None
        assert journal.get(decision_key) is None
        assert run._kernel.archive.query(kind="attempt_finished") == []
    first_workers, first_targets = worker_log.read_bytes(), target_log.read_bytes()
    assert len(first_workers.splitlines()) == 2
    assert len(first_targets.splitlines()) == 3

    with resume_run(directory) as run:
        journal = run._kernel.journal
        assert journal.get(first_key) == first
        interrupt_at(run, "rrsi:round:saved")
        second = journal.get(second_key)
        decision = journal.get(decision_key)
        assert decision["outcomes"] == [first, second]
        assert decision["winner_attempt"] == "attempt-1"
        assert run._kernel.archive.query(kind="attempt_finished") == []
        assert run._kernel.archive.evaluation("attempt-0:train") is not None
        assert run._kernel.archive.evaluation("attempt-1:train") is None
        root_id = run.root_id
    round_workers, round_targets = worker_log.read_bytes(), target_log.read_bytes()
    assert round_workers.startswith(first_workers) and len(round_workers.splitlines()) == 4
    assert round_targets.startswith(first_targets) and len(round_targets.splitlines()) == 4
    assert Counter(
        (call["snapshot"], call["task"], call["repetition"]) for call in map(json.loads, round_targets.splitlines())
    ) == Counter(
        {
            (root_id, "val", 0): 1,
            (root_id, "train", 0): 1,
            (first["result"]["candidate"], "val", 0): 1,
            (second["result"]["candidate"], "val", 0): 1,
        }
    )

    with resume_run(directory) as run:
        assert run._kernel.journal.get(decision_key) == decision
        interrupt_at(run, "rrsi:terminal:committed")
        terminal = run._kernel.archive.get("attempt-0:terminal")
        assert terminal["event"]["status"] == "rejected_gate"
        assert run._kernel.archive.get("attempt-1:terminal") is None
    assert worker_log.read_bytes() == round_workers
    assert target_log.read_bytes() == round_targets

    return decision, terminal, round_workers, round_targets


def method_recipe(root, method):
    if method == "population":
        from tests.support.gepa_window import make_gepa_config

        return make_gepa_config(root)
    if method == "ace":
        from tests.support.recipe import make_config
        from tests.system_tests.library.algorithms.ace.ace_recipe import ace_recipe

        config = ace_recipe(make_config(root), root, "online")
        config["loop"]["max_attempts"] = 2
        return config
    return rrsi_recipe(root)


def assert_gepa_continuation(run, result, first_node, first_probe, model_calls, calls):
    kernel = run._kernel
    nodes = [first_node, *run.candidates()[1:]]
    assert [node["status"] for node in nodes] == [
        "admitted",
        "rejected_filter",
        "admitted",
        "no_change",
        "no_change",
    ]
    assert [node["reason"] for node in nodes[3:]] == ["perfect_minibatch"] * 2
    assert result["reason"] == "metric_budget"
    assert result["metric_calls"] == kernel.config["effective_max_metric_calls"] == 14
    root, specialist, best = result["population"]
    assert [(row["score"], row["per_task"]) for row in (root, specialist, best)] == [
        (0.5, {"g0": 1, "g1": 0}),
        (0.4, {"g0": 0, "g1": 0.8}),
        (1, {"g0": 1, "g1": 1}),
    ]
    assert root["snapshot_id"] == run.root_id
    assert specialist["snapshot_id"] == first_node["snapshot_id"]
    selected = nodes[2]["snapshot_id"]
    assert best["snapshot_id"] == result["selected_version"] == selected
    assert [row["snapshot_id"] for row in kernel.archive.accepted_versions()] == [selected]
    assert len(run.candidates(scope="successful")) == 1
    version_state = run.version_state()
    assert version_state["current_version"] == version_state["selected_version"] == selected
    for parent, child, instruction in (
        (root, specialist, b"specialist"),
        (specialist, best, b"best"),
    ):
        snapshot = kernel.snapshots.load(child["snapshot_id"])
        assert snapshot.parent_id == parent["snapshot_id"]
        assert snapshot.files[INSTRUCTION].content == instruction
    probes = [first_probe]
    probes.extend(
        row
        for row in read_report(kernel.archive.directory)["evaluations"]
        if row["evaluation_id"].startswith(("attempt-1:probe:", "attempt-2:probe:"))
    )
    for node, probe in zip(nodes[:3], probes, strict=True):
        assert probe["snapshot_id"] == node["snapshot_id"]
        assert probe["split"] == "train" and probe["complete"]
        assert node["stages"]["filter"]
    assert len(model_calls) == 6
    assert all('"g0"' not in message[1]["content"] for message in model_calls)
    diagnosis = json.loads(model_calls[0][1]["content"])
    assert "input" in json.loads(diagnosis["rollout"]["evidence"])[0]
    assert Counter((call["snapshot"], call["task"]) for call in calls) == Counter(
        {
            (run.root_id, "train"): 1,
            (nodes[1]["snapshot_id"], "train"): 1,
            (specialist["snapshot_id"], "train"): 1,
            (selected, "train"): 3,
            (selected, "g0"): 1,
            (selected, "g1"): 1,
        }
    )


def assert_ace_continuation(run, result, first_playbook, model_calls, calls):
    kernel = run._kernel
    assert result["reason"] == "stream_finished"
    assert result["online_tasks"] == 2
    assert result["online_score"] == 0
    first = kernel.archive.get("attempt-1-reflection-0:start")["event"]
    previous = first_playbook.snapshot_id
    assert first["parent"]["snapshot_id"] == previous
    assert kernel.snapshots.load(previous) == first_playbook
    previous_book = first_playbook.files[INSTRUCTION].content
    assert b"helpful=1" in previous_book and b"lesson-1" in previous_book
    tally = kernel.snapshots.load(kernel.archive.get("attempt-1-tally:activate")["event"]["snapshot"]["snapshot_id"])
    selected = kernel.snapshots.load(result["selected_version"])
    assert tally.parent_id == previous
    assert selected.parent_id == tally.snapshot_id
    updated = previous_book.replace(b"helpful=1", b"helpful=2")
    assert tally.files[INSTRUCTION].content == updated
    assert selected.files[INSTRUCTION].content == (updated + b"\n[g-00003] helpful=0 harmful=0 :: lesson-2\n")
    assert [msg[0]["content"].partition("]")[0] + "]" for msg in model_calls] == [
        "[ACE: reflect]",
        "[ACE: reflect]",
        "[ACE: curate]",
    ]
    evidence = json.loads(json.loads(model_calls[0][1]["content"])["evidence"])
    (item,) = evidence
    assert item["task_id"] == "train-1" and item["input"]["prompt"] == "Question 1"
    assert calls == [
        dict(snapshot=previous, split="train", score=0),
        dict(snapshot=previous, split="train", score=1),
    ]


def assert_rrsi_continuation(run, result, decision, model_calls, calls):
    kernel = run._kernel
    assert result["reason"] == "attempt_limit"
    search = result["search"]
    assert search["trajectory"] == [0.5, 0.8, 0.795]
    assert search["completed_rounds"] == 2
    incumbent = decision["incumbent_id"]
    assert search["best_score"] == 0.8
    assert search["best_version"] == incumbent
    assert search["incumbent_id"] == result["selected_version"]
    (promoted,) = kernel.archive.query(kind="attempt_finished", status="promoted")
    assert promoted["event"]["attempt_id"] == "attempt-2"
    loser = kernel.archive.get("attempt-3:terminal")["event"]
    winner = promoted["event"]
    assert result["selected_version"] == winner["candidate"]["snapshot_id"]
    selected = kernel.snapshots.load(result["selected_version"])
    assert selected.parent_id == incumbent
    assert selected.files[INSTRUCTION].content == b"S=0.795;C=70;R=1;V=0"
    for event in (winner, loser):
        assert event["parent"]["snapshot_id"] == incumbent
        assert {row["evaluation_id"] for row in event["evaluation_refs"]} == {
            "attempt-1:candidate-val",
            f"{event['attempt_id']}:candidate-val",
        }
    requests = [json.loads(message[1]["content"]) for message in model_calls]
    proposals = [request for request in requests if "evolution" in request]
    assert [(req["evolution"]["round"], req["evolution"]["candidate_slot"]) for req in proposals] == [
        (1, 0),
        (1, 1),
    ]
    assert kernel.archive.evaluation("attempt-2:train") is not None
    assert kernel.archive.evaluation("attempt-3:train") is None
    assert Counter((call["snapshot"], call["task"], call["repetition"]) for call in calls) == Counter(
        {
            (incumbent, "train", 0): 1,
            (selected.snapshot_id, "val", 0): 1,
            (loser["candidate"]["snapshot_id"], "val", 0): 1,
        }
    )


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.parametrize("method", ["population", "ace", "rrsi"])
def test_checkpoint_branch_replays_the_natural_method_continuation(
    method,
    tmp_path,
    monkeypatch,
):
    source, output = tmp_path / "source", tmp_path / "continuation"
    recipe = normalize_recipe(method_recipe(tmp_path, method), base_dir=tmp_path)
    if method == "rrsi":
        decision, terminal, round_workers, round_targets = interrupt_rrsi_round(recipe, source, tmp_path)
        opening = resume_run(source)
    else:
        opening = create_run(recipe, run_dir=source)
    commit_round = OrchestrationRuntime.commit_round

    def stop_after_first_checkpoint(runtime, name, index, *args, **kwargs):
        result = commit_round(runtime, name, index, *args, **kwargs)
        if index == 0:
            assert name == method
            raise InterruptedError("first branch checkpoint committed")
        return result

    with monkeypatch.context() as interruption:
        interruption.setattr(OrchestrationRuntime, "commit_round", stop_after_first_checkpoint)
        with opening as run:
            with pytest.raises(InterruptedError, match="first branch checkpoint committed"):
                run.run()
            kernel = run._kernel
            assert kernel.journal.get("run:finished") is None
            if method == "population":
                assert kernel.archive.accepted_versions() == []
                (first_node,) = run.candidates()[1:]
                (first_probe,) = (
                    row for row in read_report(source)["evaluations"] if ":probe:" in row["evaluation_id"]
                )
            elif method == "ace":
                activated = kernel.archive.get("attempt-0-curate:activate")["event"]
                first_playbook = kernel.snapshots.load(activated["snapshot"]["snapshot_id"])
            else:
                assert kernel.journal.get("rrsi:round-0:decision") == decision
                assert kernel.archive.get("attempt-0:terminal") == terminal
                (promoted,) = kernel.archive.query(kind="attempt_finished", status="promoted")
                assert promoted["event"]["attempt_id"] == "attempt-1"
                assert promoted["event"]["candidate"]["snapshot_id"] == decision["incumbent_id"]

    history = catalog.history(source)
    (checkpoint,) = history["checkpoints"]
    assert checkpoint["completed_round"] == 1
    manifest = json.loads((source / "checkpoints/round-1.json").read_bytes())
    assert manifest["schema_version"] == 2
    assert manifest["algorithm"]["id"] == method
    source_log = tmp_path / ("worker.jsonl" if method == "rrsi" else "model.jsonl")
    worker_prefix = source_log.read_bytes()
    target_prefix = (source / "target-calls.jsonl").read_bytes()
    if method == "rrsi":
        assert (worker_prefix, target_prefix) == (round_workers, round_targets)
    elif method == "population":
        assert len(worker_prefix.splitlines()) == 2
        assert Counter(
            (call["snapshot"], call["task"]) for call in map(json.loads, target_prefix.splitlines())
        ) == Counter(
            (snapshot, task)
            for snapshot in (first_node["parent_snapshot_id"], first_node["snapshot_id"])
            for task in ("g0", "g1", "train")
        )

    branch_log = tmp_path / "branch-model.jsonl"
    # The scripted GEPA and ACE clients count earlier replies to pick their next reply.
    branch_prefix = worker_prefix if method != "rrsi" else b""
    if branch_prefix:
        branch_log.write_bytes(branch_prefix)
    selection = dict(source_run_id=history["source_run_id"], checkpoint_id="round:1")
    before = contents(source)
    created = branch.create(
        source,
        output,
        selection=selection,
        overrides={"worker": {"client": {"config": {"log": str(branch_log)}}}},
    )
    assert created["start_round"] == 2
    assert contents(source) == before
    offline = source.rename(tmp_path / "offline-source")
    first_attempt = {
        "population": "attempt-1",
        "ace": "attempt-1-reflection-0",
        "rrsi": "attempt-2",
    }[method]
    branch_targets = output / "target-calls.jsonl"

    with resume_run(output) as run:
        kernel = run._kernel
        imported = kernel.journal.get("branch:state")
        assert imported["completed_round"] == 1
        published = json.loads((offline / "checkpoints/round-1.state.json").read_bytes())
        assert imported["state"] == published
        assert kernel.archive.query(kind="attempt_started") == []
        continued = run.run()
        assert continued["status"] == "stopped"
        events = kernel.archive.query(kind="attempt_started")
        assert events[0]["event"]["attempt_id"] == first_attempt

        branch_workers = branch_log.read_bytes()
        assert branch_workers.startswith(branch_prefix)
        new_messages = branch_workers[len(branch_prefix) :].splitlines()
        assert len(new_messages) == {"population": 4, "ace": 3, "rrsi": 4}[method]
        messages = [json.loads(line) for line in new_messages]
        target_bytes = branch_targets.read_bytes()
        calls = [json.loads(line) for line in target_bytes.splitlines()]
        if method == "population":
            all_messages = [json.loads(line) for line in branch_workers.splitlines()]
            assert_gepa_continuation(run, continued, first_node, first_probe, all_messages, calls)
        elif method == "ace":
            assert_ace_continuation(run, continued, first_playbook, messages, calls)
        else:
            assert_rrsi_continuation(run, continued, decision, messages, calls)

    assert catalog.history(output)["checkpoints"][0]["completed_round"] == 2
    if method == "population":
        with resume_run(output) as run:
            assert run.run() == continued
        assert branch_log.read_bytes() == branch_workers
        assert branch_targets.read_bytes() == target_bytes
    assert source_log.read_bytes() == worker_prefix
    assert contents(offline) == before
