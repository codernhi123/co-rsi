# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Real managed processes and public Recipe assembly with a fake local Worker."""

import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest
import yaml

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.recipe import normalize_recipe
from corsi.orchestration.runtime import OrchestrationRuntime
from tests.system_tests.algorithm.rrsi.rrsi_experience import configured, proposals
from tests.unit_tests.algorithm.rrsi.rrsi_recipe import Benchmark, Target, recipe

pytestmark = pytest.mark.replay_e2e


def test_cli_yaml_init_run_audit_and_report(tmp_path):
    from corsi.cli import main

    value = recipe(tmp_path, attempts=1)
    path = tmp_path / "recipe.yaml"
    path.write_text(yaml.safe_dump(value))
    directory = tmp_path / "run"

    def command(*args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main([*args, "--format", "json"])
        assert code == 0, out.getvalue() + err.getvalue()
        return json.loads(out.getvalue())

    first = command("run", "--recipe", str(path), "--output", str(directory), "--audit-final")
    assert first["search"]["completed_rounds"] == 1
    assert first["final_audit"]["complete"]
    assert first["final_audit"]["metrics"]["score"] == 0.8
    calls = (tmp_path / "worker.jsonl").read_text()
    report = command("report", "--output", str(directory))
    assert report["selected_version"] == first["selected_version"]
    assert report["search"]["incumbent_measurement"]["score"] == 0.8
    assert command("run", "--resume", "--output", str(directory), "--audit-final") == first
    assert (tmp_path / "worker.jsonl").read_text() == calls


@pytest.mark.usefixtures("direct_evaluation")
def test_critic_failure_happens_before_candidate_val(tmp_path):
    resolved = normalize_recipe(recipe(tmp_path, attempts=1, fail_critic=True), base_dir=tmp_path)

    def stop_after_failure(label):
        if label == "rrsi:candidate:saved":
            raise InterruptedError(label)

    with create_run(resolved, run_dir=tmp_path / "run") as run:
        run._kernel.checkpoint = stop_after_failure
        with pytest.raises(InterruptedError, match="rrsi:candidate:saved"):
            run.run()
        assert not run._kernel.archive.evaluation("attempt-0:candidate-val")
        (row,) = run._kernel.archive.query(kind="attempt_finished")
        terminal = row["event"]
        assert (terminal["status"], terminal["stage"]) == ("failed", "filter")
        assert "injected critic provider error" in terminal["reason"]
        journal = run._kernel.journal
        assert journal.get("call:attempt-0:filter:identity") is not None
        assert journal.get("call:attempt-0:gate:identity") is None
        assert journal.get("rrsi:attempt-0:outcome")["result"]["status"] == "failed"
    calls = [
        json.loads(json.loads(line)[1]["content"]) for line in (tmp_path / "worker.jsonl").read_text().splitlines()
    ]
    assert len(calls) == 2 and "evolution" in calls[0] and "edits" in calls[1]


@pytest.mark.usefixtures("direct_evaluation")
def test_unknown_worker_usage_rejects_candidates_without_budget_stop(tmp_path):
    from corsi.substrate.metering.llm_meter import UsageRecorder

    resolved = normalize_recipe(recipe(tmp_path, attempts=1, incomplete=True), base_dir=tmp_path)
    with create_run(resolved, run_dir=tmp_path / "run") as run:
        result = run.run()
        assert result["search"]["completed_rounds"] == 1
        assert result["reason"] == "attempt_limit"
        assert result["selected_version"] == run.root_id
        assert len((tmp_path / "worker.jsonl").read_text().splitlines()) == 2
        terminals = run._kernel.archive.query(kind="attempt_finished")
        assert len(terminals) == 2
        for index, row in enumerate(terminals):
            terminal = row["event"]
            assert (terminal["status"], terminal["stage"]) == ("failed", "optimize")
            assert "usage incomplete" in terminal["reason"]
            assert run._kernel.journal.get(f"call:attempt-{index}:filter:identity") is None
            assert run._kernel.journal.get(f"call:attempt-{index}:gate:identity") is None
        worker_facts = [
            fact for fact in UsageRecorder(run._kernel.archive).facts() if fact["context"]["purpose"] == "worker_usage"
        ]
        assert len(worker_facts) == 2
        assert all(not fact["usage"]["complete"] and fact["context"]["stage"] == "optimize" for fact in worker_facts)


@pytest.mark.usefixtures("direct_evaluation")
@pytest.mark.parametrize(
    "token_limit,complete",
    [(302, False), (303, True)],
    ids=["budget-before-final-grade", "budget-after-final-grade"],
)
def test_calibration_reuses_only_unchanged_baseline_and_does_not_call_worker(tmp_path, token_limit, complete):
    value = recipe(tmp_path, attempts=1)
    value["orchestrator"]["config"].update(noise_band=None, calibration_repeats=3)
    value["evaluation"]["benchmark"].update(module=__name__, name="MeteredCalibrationBenchmark")
    value["loop"]["budget"]["token_limit"] = token_limit
    with create_run(normalize_recipe(value, base_dir=tmp_path), run_dir=tmp_path / "run") as run:
        result = run.run()
        assert result["reason"] == "budget_exhausted"
        assert result["selected_version"] == run.root_id
        assert result["search"]["completed_rounds"] == 0
        assert result["usage"]["known_tokens"] == token_limit
        assert not run._kernel.archive.query(kind="attempt_started")
        runtime = OrchestrationRuntime(run._kernel)
        conditions = runtime.evaluation_report("baseline")["conditions"]
        ids = ["baseline", "rrsi:calibration-1", "rrsi:calibration-2"]
        reports = [runtime.evaluation_report(key) for key in ids]
        assert all(r["snapshot_id"] == run.root_id and r["conditions"] == conditions for r in reports)
        assert [r["complete"] for r in reports] == [True, True, complete]
        saved = run._kernel.journal.get("rrsi:calibration")
        assert result["search"]["calibration"] == saved
        if complete:
            assert saved["evaluation_ids"] == ids
            assert saved["scores"] == [0.5, 0.5, 0.5] and saved["delta"] == 0
            assert reports[-1]["items"][0]["status"] == "graded"
        else:
            assert saved is None
            assert reports[-1]["items"][0]["reason"] == "budget_exhausted"
    assert not (tmp_path / "worker.jsonl").exists()


@pytest.mark.usefixtures("direct_evaluation")
def test_saved_calibration_supplies_first_plan_without_regrading(tmp_path, monkeypatch):
    value = recipe(tmp_path, attempts=1)
    value["orchestrator"]["config"].update(noise_band=None, calibration_repeats=2)
    value["target"]["adapter"].update(module=__name__, name="VaryingCalibrationTarget")
    directory = tmp_path / "run"

    def interrupt_after(journal, key):
        put = journal.put

        def write(record_key, value):
            saved = put(record_key, value)
            if record_key == key:
                raise InterruptedError(key)
            return saved

        monkeypatch.setattr(journal, "put", write)

    with create_run(normalize_recipe(value, base_dir=tmp_path), run_dir=directory) as run:
        journal = run._kernel.journal
        interrupt_after(journal, "rrsi:calibration")
        with pytest.raises(InterruptedError, match="rrsi:calibration"):
            run.run()
        calibration = journal.get("rrsi:calibration")
        assert calibration["scores"] == [0.5, 0.75]
        assert calibration["evaluation_ids"] == ["baseline", "rrsi:calibration-1"]
        assert calibration["delta"] > 0
        assert journal.get("rrsi:round-0:plan") is None
    target_log = directory / "target-calls.jsonl"
    calls = target_log.read_bytes()
    assert len(calls.splitlines()) == 2

    with resume_run(directory) as run:
        journal = run._kernel.journal
        interrupt_after(journal, "rrsi:round-0:plan")
        with pytest.raises(InterruptedError, match="rrsi:round-0:plan"):
            run.run()
        assert journal.get("rrsi:calibration") == calibration
        plan = journal.get("rrsi:round-0:plan")
        assert plan["feedback"]["delta"] == calibration["delta"]
    assert target_log.read_bytes() == calls
    assert not (tmp_path / "worker.jsonl").exists()


class VaryingCalibrationTarget(Target):
    def execute(self, snapshot_id, task, *, timeout):
        log = Path(self.runtime["directory"]) / "target-calls.jsonl"
        result = super().execute(snapshot_id, task, timeout=timeout)
        if len(log.read_text().splitlines()) == 2:
            result["output"]["score"] = 0.75
        return result


class MeteredCalibrationBenchmark(Benchmark):
    metering = "external"

    def grade(self, task, output, *, timeout):
        return dict(
            scores=super().grade(task, output, timeout=timeout)["scores"],
            artifacts=[],
            token_usage=dict(provider="fixture", model="fixture", usage=dict(input_tokens=1, output_tokens=0)),
        )


@pytest.mark.usefixtures("direct_evaluation")
def test_critic_rejection_feedback_survives_into_next_round(tmp_path):
    directory = tmp_path / "run"
    resolved = configured(tmp_path, stall_window=1, reject_critic=True)
    worker_log = tmp_path / "worker.jsonl"
    target_log = directory / "target-calls.jsonl"

    def stop_after_decision(label):
        if label == "rrsi:round:saved":
            raise InterruptedError("first RRSI decision saved")

    round_key = "rrsi:round-0:decision"

    def stop_after_first_outcome(label):
        if label == "rrsi:candidate:saved":
            raise InterruptedError("first rejection saved")

    with create_run(resolved, run_dir=directory) as run:
        run._kernel.checkpoint = stop_after_first_outcome
        with pytest.raises(InterruptedError, match="first rejection saved"):
            run.run()
        first = run._kernel.journal.get("rrsi:attempt-0:outcome")
        assert first["result"]["status"] == "rejected_filter"
        assert run._kernel.journal.get(round_key) is None
        assert not run._kernel.archive.query(kind="experience_recorded")
    first_requests = worker_log.read_bytes()
    first_targets = target_log.read_bytes()
    assert len(first_requests.splitlines()) == len(first_targets.splitlines()) == 2

    with resume_run(directory) as run:
        run._kernel.checkpoint = stop_after_decision
        with pytest.raises(InterruptedError, match="first RRSI decision saved"):
            run.run()
        assert run._kernel.journal.get("rrsi:attempt-0:outcome") == first
        saved = run._kernel.journal.get(round_key)
        assert saved["winner_attempt"] is None
        assert [item["result"]["status"] for item in saved["outcomes"]] == [
            "rejected_filter",
            "rejected_filter",
        ]

    assert worker_log.read_bytes().startswith(first_requests)
    assert target_log.read_bytes().startswith(first_targets)
    previous_requests = worker_log.read_text().splitlines()
    previous_targets = target_log.read_text().splitlines()
    assert len(previous_requests) == 4
    assert len(previous_targets) == 2

    def stop_at_worker_receipt(label):
        if label == "optimize:result":
            raise InterruptedError("first resumed proposal received")

    with resume_run(directory) as run:
        journal = run._kernel.journal
        assert journal.get("rrsi:round-1:decision") is None
        run._kernel.checkpoint = stop_at_worker_receipt
        with pytest.raises(InterruptedError, match="first resumed proposal received"):
            run.run()
        assert journal.get(round_key) == saved
        assert journal.get("rrsi:round-1:decision") is None
        assert journal.get("run:finished") is None
        experience = run._kernel.archive.query(kind="experience_recorded")
        assert [row["event"]["attempt_id"] for row in experience] == ["attempt-0", "attempt-1"]
        terminals = run._kernel.archive.query(kind="attempt_finished")
        assert [row["event"]["status"] for row in terminals] == ["rejected_filter"] * 2

    requests = worker_log.read_text().splitlines()
    assert requests[:4] == previous_requests and len(requests) == 5
    target_calls = target_log.read_text().splitlines()
    assert target_calls == previous_targets and len(target_calls) == 2

    initial, sibling, resumed = proposals(tmp_path)
    # Under P0-8c, RRSIPatch reads only redacted StateView records and never receives raw val evaluations.
    for request in (initial, sibling, resumed):  # test-lint: allow-loop (asserts redaction across one run's payloads)
        history = request.get("experience_history")
        if history is not None:
            assert all("evaluations" not in rec for rec in history["records"])
            assert "metrics" not in json.dumps(history)
    feedback = resumed["evolution"]
    assert (feedback["round"], feedback["candidate_slot"]) == (1, 0)
    assert feedback["untried"] == ["prompt"]
    assert feedback["winning_components"] == []
    assert len(feedback["recent_edits"]) == 2
    for edit in feedback["recent_edits"]:
        assert edit["hypothesis"] == "one fixture procedure"
        assert edit["component"] == "prompt" and edit["won"] is False
        assert edit["delta_score"] is None and edit["delta_cost"] is None
        assert edit["rejection"]["stage"] == "filter"
        assert edit["rejection"]["reason"] == "fixture: task-specific mechanism is unsupported"
    assert "private/answer" not in json.dumps(resumed)


@pytest.mark.usefixtures("direct_evaluation")
def test_zero_cost_candidate_does_not_poison_following_rounds(tmp_path):
    resolved = normalize_recipe(recipe(tmp_path, zero_cost_candidate=True), base_dir=tmp_path)
    selection_key = "attempt-2:select"
    with create_run(resolved, run_dir=tmp_path / "run") as run:
        kernel = run._kernel

        def stop_after_next_parent(label):
            if label == "call:committed" and kernel.journal.get(f"call:{selection_key}:terminal"):
                raise InterruptedError("next parent selected")

        kernel.checkpoint = stop_after_next_parent
        with pytest.raises(InterruptedError, match="next parent selected"):
            run.run()

        runtime = OrchestrationRuntime(kernel)
        rejected = kernel.archive.get("attempt-0:terminal")["event"]
        assert rejected["status"] == "rejected_gate"
        assert json.loads(rejected["reason"])["reason"] == "nonpositive_candidate_cost"
        report = runtime.evaluation_report("attempt-0:candidate-val")
        assert report["complete"] and report["failure_scored"] == 0
        assert report["metrics"]["tokens"] == 0
        (graded,) = report["items"]
        assert graded["status"] == "graded" and graded["score_source"] == "graded"
        assert graded["scores"]["tokens"] == 0
        promoted = kernel.archive.get("attempt-1:terminal")["event"]
        assert promoted["status"] == "promoted"
        incumbent = promoted["candidate"]["snapshot_id"]
        assert incumbent != rejected["candidate"]["snapshot_id"]

        plan = kernel.journal.get("rrsi:round-1:plan")
        assert plan["parent_measurement"]["cost"] == 100
        assert plan["parent_measurement"]["score"] == 0.6
        next_parent = decode(kernel.journal.get(selection_key)["value"])
        assert next_parent.parent_id == plan["incumbent_id"] == incumbent
        assert kernel.journal.get("call:attempt-2:rollout:identity") is None
    assert len((tmp_path / "worker.jsonl").read_text().splitlines()) == 4


@pytest.mark.usefixtures("direct_evaluation")
def test_rrsi_with_observable_binary_keeps_resource_and_delivers_text_proposals(tmp_path):
    value = recipe(tmp_path, attempts=1)
    resource = b"\xff\xfe\x00binary reference"
    (tmp_path / "seed/reference.bin").write_bytes(resource)
    value["scope"]["readonly"] = ["reference.bin"]
    directory = tmp_path / "run"

    def stop_at_filter(label):
        if label == "filter:committed":
            raise InterruptedError(label)

    with create_run(normalize_recipe(value, base_dir=tmp_path), run_dir=directory) as run:
        kernel = run._kernel
        kernel.checkpoint = stop_at_filter
        with pytest.raises(InterruptedError, match="filter:committed"):
            run.run()
        assert decode(kernel.journal.get("attempt-0:filter")["value"]).accepted
        candidate_id = decode(kernel.journal.get("attempt-0:optimize")["value"])[0]
        root = kernel.snapshots.load(run.root_id)
        candidate = kernel.snapshots.load(candidate_id)
        assert candidate.parent_id == root.snapshot_id
        assert candidate.files["reference.bin"].content == root.files["reference.bin"].content == resource
    messages = [json.loads(line) for line in (tmp_path / "worker.jsonl").read_text().splitlines()]
    proposals = [
        json.loads(message[1]["content"]) for message in messages if "evolution" in json.loads(message[1]["content"])
    ]
    (payload,) = proposals
    assert next(f for f in payload["files"] if f["path"] == "reference.bin") == dict(
        path="reference.bin", access="readonly", omitted="not UTF-8"
    )
