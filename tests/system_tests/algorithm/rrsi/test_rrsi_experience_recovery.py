# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""RRSI experience follows committed rounds and keeps frozen Gate references."""

import json

import pytest

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.recipe import normalize_recipe
from corsi.kernel.state.experience import evidence_for
from corsi.report.reporting import read_report
from tests.system_tests.algorithm.rrsi.rrsi_experience import configured, proposals
from tests.unit_tests.algorithm.rrsi.rrsi_recipe import recipe

pytestmark = pytest.mark.replay_e2e


@pytest.mark.usefixtures("direct_evaluation")
def test_resume_round_projection_preserves_winners_and_gate_experience(tmp_path):
    directory = tmp_path / "run"
    worker_log = tmp_path / "worker.jsonl"
    target_log = directory / "target-calls.jsonl"
    summaries = []

    def observe_summaries(run):
        execute = run._kernel.executor.execute

        def observe(execution_id, operator, method, args, **kwargs):
            if method == "summarize":
                summaries.append((kwargs.get("deadline"), callable(kwargs.get("cancelled"))))
            return execute(execution_id, operator, method, args, **kwargs)

        run._kernel.executor.execute = observe

    def stop_at(checkpoint):
        def stop(point):
            if point == checkpoint:
                raise InterruptedError(checkpoint)

        return stop

    round_key = "rrsi:round-0:decision"
    first_outcome = "rrsi:attempt-0:outcome"
    with create_run(configured(tmp_path), run_dir=directory) as run:
        root = run.root_id
        run._kernel.checkpoint = stop_at("rrsi:candidate:saved")
        with pytest.raises(InterruptedError, match="rrsi:candidate:saved"):
            run.run()
        outcome = run._kernel.journal.get(first_outcome)
        assert outcome["attempt_id"] == "attempt-0"
        assert run._kernel.journal.get(round_key) is None
        assert not run._kernel.archive.query(kind="experience_recorded")
    first_candidate_worker_calls = worker_log.read_bytes()
    first_candidate_target_calls = target_log.read_bytes()
    assert len(first_candidate_worker_calls.splitlines()) == 2
    assert len(first_candidate_target_calls.splitlines()) == 3

    with resume_run(directory) as run:
        run._kernel.checkpoint = stop_at("rrsi:terminal:committed")
        with pytest.raises(InterruptedError, match="rrsi:terminal:committed"):
            run.run()
        deadline = run._kernel.deadline
        assert deadline is not None
        decision = run._kernel.journal.get(round_key)
        assert decision["outcomes"][0] == outcome
        first = run._kernel.archive.get("attempt-0:terminal")
        assert first["event"]["status"] == "rejected_gate"
        assert "round_rank_not_selected" in first["event"]["reason"]
        assert decision["winner_attempt"] == "attempt-1"
        assert run._kernel.archive.get("attempt-1:terminal") is None
        assert not run._kernel.archive.query(kind="experience_recorded")

    first_workers = worker_log.read_bytes()
    first_targets = target_log.read_bytes()
    assert first_workers.startswith(first_candidate_worker_calls)
    assert first_targets.startswith(first_candidate_target_calls)
    assert len(first_workers.splitlines()) == 4
    assert len(first_targets.splitlines()) == 4
    with resume_run(directory) as run:
        observe_summaries(run)
        run._kernel.checkpoint = stop_at("experience:committed")
        with pytest.raises(InterruptedError, match="experience:committed"):
            run.run()
        assert run._kernel.journal.get(round_key) == decision
        assert run._kernel.archive.get("attempt-0:terminal") == first
        assert run._kernel.archive.get("attempt-1:terminal") is None
        (saved_experience,) = run._kernel.archive.query(kind="experience_recorded")
        assert saved_experience["event"]["attempt_id"] == "attempt-0"
        assert run._kernel.journal.get("rrsi:round-1:plan") is None
    assert summaries == [(deadline, True)]
    assert worker_log.read_bytes() == first_workers
    assert target_log.read_bytes() == first_targets

    with resume_run(directory) as run:
        observe_summaries(run)
        result = run.run()
        kernel = run._kernel
        assert result["reason"] == "attempt_limit"
        second = kernel.journal.get("rrsi:round-1:decision")
        assert second["winner_attempt"] == "attempt-2"
        assert second["parent_id"] == decision["incumbent_id"]
        assert decision["parent_id"] == root
        for saved in (decision, second):
            assert {row["result"]["parent"] for row in saved["outcomes"]} == {saved["parent_id"]}
        search = result["search"]
        assert search["trajectory"] == [0.5, 0.8, 0.795]
        assert search["best_score"] == 0.8
        assert search["best_version"] == decision["incumbent_id"]
        assert result["selected_version"] == search["incumbent_id"] == second["incumbent_id"]
        assert result["selected_version"] != search["best_version"]
        assert len(result["versions"]) == 3

        experience = kernel.archive.query(kind="experience_recorded")
        assert kernel.archive.get("attempt-1:terminal")["event"]["status"] == "promoted"
        assert experience[0] == saved_experience
        rows = [entry["event"]["experience"] for entry in experience]
        assert [row["attempt_id"] for row in rows] == [f"attempt-{i}" for i in range(4)]
        for row in rows:
            event = kernel.archive.get(row["attempt_id"] + ":terminal")["event"]
            gates = [ref["evaluation_id"] for ref in event["evaluation_refs"]]
            assert gates
            assert [item["evaluation_id"] for item in row["evaluations"] if item["split"] == "val"] == gates
        with pytest.raises(ValueError, match="does not match"):
            evidence_for(kernel, first["event"], parent_val_evaluation="attempt-3:candidate-val")
        for winner, parent_eval in (  # test-lint: allow-loop (asserts chained winner refs from one run)
            ("attempt-1", "baseline"),
            ("attempt-2", "attempt-1:candidate-val"),
        ):
            event = kernel.archive.get(winner + ":terminal")["event"]
            assert {ref["evaluation_id"] for ref in event["evaluation_refs"]} == {
                parent_eval,
                f"{winner}:candidate-val",
            }

        assert kernel.archive.evaluation("attempt-0:train") is not None
        assert kernel.archive.evaluation("attempt-1:train") is None
        assert kernel.archive.evaluation("attempt-2:train") is not None
        assert kernel.archive.evaluation("attempt-3:train") is None
        assert result["usage"]["incomplete_usage"] == 7  # deterministic grading; cached train reused per round
        assert kernel.meter.summary(purpose="target_usage")["incomplete_usage"] == 0
        assert kernel.meter.summary(purpose="worker_usage")["incomplete_usage"] == 0
        completed_workers, completed_targets = worker_log.read_bytes(), target_log.read_bytes()
        assert run.run() == result
        assert kernel.archive.query(kind="experience_recorded") == experience

    assert summaries == [(deadline, True)] * 4
    assert completed_workers.startswith(first_workers) and len(completed_workers.splitlines()) == 8
    assert completed_targets.startswith(first_targets) and len(completed_targets.splitlines()) == 7
    assert b"private/answer" not in completed_workers and b'"split": "test"' not in completed_workers
    report = read_report(directory)
    assert report["search"]["completed_rounds"] == 2
    with resume_run(directory) as run:
        assert run.run() == result
        assert run._kernel.archive.query(kind="experience_recorded") == experience
    assert (worker_log.read_bytes(), target_log.read_bytes()) == (completed_workers, completed_targets)

    calls = proposals(tmp_path)
    assert len(calls) == 4
    # Under P0-8c, raw val-bearing rrsi_experiences are never injected; RRSIPatch only sees redacted StateView records.
    for call in calls:
        history = call.get("experience_history")
        if history is not None:
            assert history["omitted"] == 0
            assert all("evaluations" not in rec for rec in history["records"])
            assert "metrics" not in json.dumps(history)


@pytest.mark.usefixtures("direct_evaluation")
def test_model_summary_is_not_recalled_after_committed_experience_recovery(tmp_path):
    value = recipe(tmp_path, attempts=1)
    value["experience"] = dict(
        operator=dict(use="model_summary"),
        model=dict(
            client=dict(
                module="tests.support.recipe_components",
                name="OfflineModel",
                config=dict(log="summary-model.jsonl"),
            ),
            provider="test",
            model_name="offline",
        ),
    )
    directory = tmp_path / "run"

    class Interrupted(BaseException):
        pass

    def stop(point):
        if point == "experience:committed":
            raise Interrupted()

    with create_run(normalize_recipe(value, base_dir=tmp_path), run_dir=directory) as run:
        run._kernel.checkpoint = stop
        with pytest.raises(Interrupted):
            run.run()
        (first,) = run._kernel.archive.query(kind="experience_recorded")
        assert first["event"]["attempt_id"] == "attempt-0"
        assert all(run._kernel.archive.get(f"attempt-{index}:terminal") for index in range(2))
        assert run._kernel.journal.get("rrsi:round-1:plan") is None
    summary_log = tmp_path / "summary-model.jsonl"
    before = summary_log.read_bytes().splitlines()
    assert len(before) == 1
    with resume_run(directory) as run:
        result = run.run()
        assert result["reason"] == "attempt_limit"
        rows = run._kernel.archive.query(kind="experience_recorded")
        assert [row["event"]["attempt_id"] for row in rows] == ["attempt-0", "attempt-1"]
        assert rows[0] == first
        assert all(row["event"]["experience"]["summary_source"] == "operator" for row in rows)
        completed = summary_log.read_bytes().splitlines()
        assert completed[:1] == before and len(completed) == 2
        assert run.run() == result
        assert summary_log.read_bytes().splitlines() == completed
