# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evaluation scheduling, scoring and feedback boundaries."""

import math

import pytest

from corsi.contracts.benchmark import AdapterError, Task, metric, prepared_benchmark
from corsi.contracts.evaluation import validate_report
from corsi.substrate.evaluation.evaluator import Evaluator, Recovery, operator_feedback
from tests.support.benchmark import evaluation_prepared
from tests.support.evaluation import Benchmark, Target, run, setup

pytestmark = pytest.mark.unit


def test_explicit_public_grading_projection_survives_feedback_without_private_calls():
    public = {"cases": [{"case_id": "case-1", "elapsed_us": 2.5}]}
    for failure in (False, True):
        evaluator, _, benchmark, _ = setup("val")

        def grade(*args, _failure=failure, **kwargs):
            if _failure:
                raise AdapterError("private grading error", facts={"public_feedback": public, "answer": "hidden"})
            return dict(
                scores={"score": 1},
                artifacts=[{"path": "private.json", "sha256": "d" * 64}],
                public_feedback=public,
            )

        benchmark.grade = grade
        report = run(evaluator, split="val")
        visible = operator_feedback(report)
        assert visible["public_feedback"][0]["public_feedback"] == public
        assert "hidden" not in str(visible) and "private" not in str(visible)
        assert operator_feedback(dict(report, split="test")) is None
        train = operator_feedback(dict(report, split="train"))
        assert train["items"][0]["public_feedback"] == public
        assert all(c["stage"] == "execute" for i in train["items"] for c in i["calls"])


def test_grade_retry_keeps_output_and_zero_stops():
    evaluator, target, benchmark, facts = setup(failures=2)
    report = run(evaluator)
    assert report["complete"] and report["valid"] == 10
    assert len(target.calls) == 10 and benchmark.calls == 12
    assert report["items"][0]["retries"] == 2
    assert [f["kind"] for f in facts[:6]] == [
        "plan",
        "call_started",
        "call",
        "call_started",
        "call",
        "recovery",
    ]
    assert report["denominator"] == 10


def test_exhaustion_continues_and_preserves_failure_scoring():
    evaluator, target, _, _ = setup(failures=3)
    report = run(evaluator)
    assert len(target.calls) == 10
    assert report["errors"] == 1 and report["valid"] == 9
    assert report["coverage"] == 0.9 and report["denominator"] == 10
    assert report["complete"] and report["failure_scored"] == 1


@pytest.mark.parametrize("other_failure", [False, True])
@pytest.mark.parametrize("kind", ["model_call_budget", "execution_timeout"])
def test_scored_task_failure_keeps_remaining_tasks_and_full_denominator(kind, other_failure):
    evaluator, target, benchmark, _ = setup("test")
    target.requires_usage = True
    field = f"score_on_{kind}"
    setattr(target, field, True)
    retries = 3 if kind == "execution_timeout" else 0
    dispatches = []

    def execute(snapshot_id, task, *, timeout):
        dispatches.append(task.task_id)
        if task.task_id == "0":
            raise AdapterError("Settled task failure", retryable=bool(retries), facts={"task_failure_kind": kind})
        if task.task_id == "1" and other_failure:
            raise AdapterError("Other execution failed")
        return dict(
            status="completed",
            output=task.public_input,
            elapsed=0.1,
            token_usage=dict(
                provider="fixture",
                model="target",
                complete=True,
                call_count=1,
                usage=dict(input_tokens=1, output_tokens=1),
            ),
        )

    target.execute = execute
    benchmark.grade = lambda *args, **kwargs: dict(scores={"score": 1}, artifacts=[])
    report = run(evaluator, split="test", recovery=Recovery(max_retries=3, initial_delay=0, max_delay=0))

    assert set(dispatches) == {str(task) for task in range(10)}
    assert len(dispatches) == 10 + retries and dispatches.count("0") == 1 + retries
    assert report["conditions"]["require_all_graded"] is True
    assert report["conditions"][field] is True
    assert report["complete"] is not other_failure
    assert report["denominator"] == 10 and report["not_started"] == 0
    expected_graded = 8 if other_failure else 9
    assert report["valid"] == expected_graded
    assert report["failure_scored"] == 10 - expected_graded
    assert report["metrics"]["score"] == pytest.approx(expected_graded / 10)
    capped = next(item for item in report["items"] if item["task_id"] == "0")
    assert (capped["status"], capped["failure_kind"], capped["score_source"]) == (
        "error",
        kind,
        "failure",
    )
    assert capped["scores"] == {"score": 0} and capped["retries"] == retries
    if retries:
        capped["retries"] -= 1
        with pytest.raises(ValueError, match="Invalid scored execution timeout"):
            validate_report(report)


def test_execution_timeout_scoring_does_not_override_fatal_facility_failure():
    evaluator, target, benchmark, _ = setup("test")
    target.requires_usage = True
    target.score_on_execution_timeout = True
    dispatched = []

    def execute(snapshot_id, task, *, timeout):
        dispatched.append(task.task_id)
        raise AdapterError(
            "Sandbox cleanup unconfirmed",
            fatal=True,
            facts={"task_failure_kind": "execution_timeout"},
        )

    target.execute = execute
    report = run(evaluator, split="test")

    assert len(dispatched) == 1 and benchmark.calls == 0
    assert not report["complete"] and report["not_started"] == 9
    first = next(item for item in report["items"] if item["task_id"] == dispatched[0])
    assert first["failure_kind"] == "facility"


@pytest.mark.parametrize("max_retries", [0, 2])
def test_excluded_timeout_preserves_failure_without_scoring(max_retries):
    from corsi.substrate.scheduling.retry_policy import RetryPolicy

    evaluator, target, _, _ = setup("test")
    target.requires_usage = True
    target.score_on_execution_timeout = True
    evaluator.retry_policy = RetryPolicy(max_retries=max_retries)

    def execute(snapshot_id, task, *, timeout):
        raise AdapterError("working_limit", retryable=True, facts={"task_failure_kind": "execution_timeout"})

    target.execute = execute
    report = run(evaluator, split="test", recovery=Recovery(max_retries=max_retries))
    validate_report(report)
    assert not report["complete"]
    assert all((item["failure_kind"], item["retries"]) == ("permanent", 0) for item in report["items"])


def test_failure_score_completes_gate_without_changing_coverage():
    benchmark = Benchmark(failures=3)
    benchmark.failure_scores = {"score": -1}
    evaluator, _, _, _ = setup("val", benchmark=benchmark)
    report = run(evaluator, split="val")
    assert report["complete"] and report["denominator"] == 10
    assert report["coverage"] == 0.9 and report["failure_scored"] == 1
    assert report["metrics"]["score"] == -0.1
    assert "items" not in operator_feedback(report)
    assert operator_feedback(dict(report, split="test")) is None


def test_required_execution_evidence_blocks_grading_and_formal_completeness():
    evaluator, target, benchmark, _ = setup("val")
    missing = {"name": "result.json", "required": True, "complete": False, "reason": "missing"}
    target.execute = lambda *args, **kwargs: dict(
        status="completed",
        output="valid answer",
        elapsed=0,
        artifacts=[],
        execution_artifacts={"complete": False, "artifacts": [missing]},
    )
    result = run(evaluator, split="val")
    item = result["items"][0]
    assert benchmark.calls == 0
    assert not result["complete"] and result["errors"] == 1
    assert item["evidence_incomplete"] and item["failed_stage"] == "execute"
    assert item["calls"][0]["failure_facts"]["execution_artifacts"]["artifacts"] == [missing]


def test_subset_and_repetitions():
    evaluator, target, _, _ = setup()
    report = run(evaluator, task_ids=("2", "1"), repetitions=3)
    assert report["planned"] == 6 and report["complete"]
    assert set(target.calls) == {"1", "2"}
    assert len({(i["task_id"], i["repetition"]) for i in report["items"]}) == 6


def test_invalid_plan_has_no_side_effects():
    evaluator, target, _, facts = setup()
    for kwargs in (
        dict(task_ids=("bad",)),
        dict(repetitions=0),
        dict(execution_timeout=float("inf")),
        dict(recovery=Recovery(max_retries=-1)),
    ):
        with pytest.raises(ValueError):
            run(evaluator, **kwargs)
    assert not facts and not target.calls


def test_empty_and_cancelled():
    evaluator, _, _, _ = setup()
    assert not run(evaluator, task_ids=())["complete"]
    report = run(evaluator, cancelled=lambda: True)
    assert report["not_started"] == 10 and report["complete"]
    assert report["failure_scored"] == 10 and report["coverage"] == 0


def test_storage_error_stops_without_reexecuting():
    facts = []

    def save(fact):
        facts.append(fact)
        if fact["kind"] == "call":
            raise OSError("disk full")

    evaluator, target, benchmark, _ = setup(save=save)
    with pytest.raises(OSError):
        run(evaluator)
    assert len(target.calls) == 1 and benchmark.calls == 0
    assert facts[-1]["call"]["result"]["output"] == {"n": 0}


def test_conditions_exclude_snapshot_and_include_grader():
    evaluator, _, benchmark, _ = setup()
    first = run(evaluator)
    second = evaluator.evaluate(run_id="r", evaluation_id="e2", snapshot_id="other", split="train")
    assert first["conditions_id"] == second["conditions_id"]
    benchmark.grader_id = "changed"
    assert run(evaluator)["conditions_id"] == first["conditions_id"]
    another, _, _, _ = setup(benchmark=benchmark)
    assert run(another)["conditions_id"] != first["conditions_id"]


def test_validation_accepts_reordering_rejects_identity_errors():
    import copy

    from corsi.substrate.evaluation.evaluator import validate_comparable, validate_report

    evaluator, _, _, _ = setup("val")
    report = run(evaluator, split="val")
    other = copy.deepcopy(report)
    other["items"].reverse()
    validate_comparable(report, other)
    for mutation in ("duplicate", "snapshot", "missing"):
        broken = copy.deepcopy(report)
        if mutation == "duplicate":
            broken["items"].append(broken["items"][0])
        elif mutation == "snapshot":
            broken["items"][0]["snapshot_id"] = "wrong"
        else:
            broken["items"].pop()
        with pytest.raises(ValueError):
            validate_report(broken)


def test_target_recovery_and_fatal_stop():
    evaluator, target, _, _ = setup()
    execute = target.execute
    calls = []

    def unstable(snapshot_id, task, *, timeout):
        calls.append(task.task_id)
        if len(calls) == 1:
            raise AdapterError("temporary", retryable=True)
        return execute(snapshot_id, task, timeout=timeout)

    target.execute = unstable
    report = run(evaluator)
    assert report["complete"] and calls[:2] == ["0", "0"]

    def fatal(*args, **kwargs):
        raise AdapterError("shared facility down", fatal=True)

    target.execute = fatal
    report = run(evaluator)
    assert report["errors"] == 1 and report["not_started"] == 9


def test_total_deadline_includes_backoff():
    evaluator, target, _, _ = setup(failures=20)
    now = [0.0]

    def clock():
        return now[0]

    evaluator.clock = clock
    evaluator.wall_clock = clock

    def sleep(delay):
        now[0] += delay

    def jitter(low, high):
        return high

    evaluator.sleep = sleep
    evaluator.jitter = jitter
    report = run(evaluator, total_timeout=0.5)
    assert math.isclose(now[0], 0.5, rel_tol=0, abs_tol=1e-12) and len(target.calls) == 1
    assert report["cancelled"] == 1 and report["not_started"] == 9


def test_gate_rejects_missing_parent():
    from corsi.contracts.validation import InvalidEvaluationResult, validate_gate_inputs

    evaluator, _, _, _ = setup("val")
    report = run(evaluator, split="val")
    for missing in (None, {}, 0):
        with pytest.raises(InvalidEvaluationResult):
            validate_gate_inputs(
                report,
                missing,
                candidate_id="snapshot",
                parent_id="snapshot",
                conditions=report["conditions"],
            )


def test_gate_rejects_changed_conditions():
    import copy

    from corsi.contracts.validation import InvalidEvaluationResult, validate_gate_inputs

    evaluator, _, _, _ = setup("val")
    report = run(evaluator, split="val")
    for key, value in (
        ("grader", "different"),
        ("runtime", "different"),
        ("repetitions", 2),
        ("seed", 12),
        ("execution_timeout", 30),
        ("tasks", [["other", "content"]]),
    ):
        parent = copy.deepcopy(report)
        parent["conditions"][key] = value
        with pytest.raises(InvalidEvaluationResult):
            validate_gate_inputs(
                report,
                parent,
                candidate_id="snapshot",
                parent_id="snapshot",
                conditions=report["conditions"],
            )


def test_nonfinite_or_malformed_metrics():
    from corsi.contracts.evaluation import validate_report

    evaluator, _, _, _ = setup()
    base = run(evaluator)
    for score in (float("nan"), float("inf"), True, "0.5"):
        base["items"][0]["scores"]["score"] = score
        with pytest.raises(ValueError):
            validate_report(base)


def test_gate_rejects_other_splits():
    from corsi.contracts.validation import InvalidEvaluationResult, validate_gate_inputs

    for split in ("train", "test"):
        evaluator, _, _, _ = setup(split)
        report = run(evaluator, split=split)
        with pytest.raises(InvalidEvaluationResult):
            validate_gate_inputs(
                report,
                report,
                candidate_id="snapshot",
                parent_id="snapshot",
                conditions=report["conditions"],
            )


def test_rollout_rejects_non_train_feedback():
    from corsi.contracts.validation import InvalidEvaluationResult, validate_train_feedback

    for split in ("val", "test"):
        evaluator, _, _, _ = setup(split)
        report = run(evaluator, split=split)
        with pytest.raises(InvalidEvaluationResult):
            validate_train_feedback(report, parent_id="snapshot", conditions=report["conditions"])


def test_malformed_execution_usage_does_not_crash_metric_or_gate_projection():
    from corsi.contracts.benchmark import observed_tokens
    from corsi.substrate.evaluation.evaluator import validation_feedback

    for receipt, tokens in (
        ("malformed", 0),
        ({"complete": True, "usage": "malformed"}, 0),
        ({"complete": True, "usage": {"input_tokens": 7, "output_tokens": -1}}, 7),
    ):
        benchmark = Benchmark()
        benchmark.metrics = dict(benchmark.metrics, tokens=observed_tokens())
        evaluator, target, _, _ = setup("val", benchmark=benchmark)
        execute = target.execute
        target.execute = lambda *args, _e=execute, _r=receipt, **kwargs: dict(_e(*args, **kwargs), token_usage=_r)

        report = run(evaluator, split="val")
        assert report["complete"]
        assert report["metrics"]["tokens"] == tokens
        assert validation_feedback(report)["usage_complete"] is False


def test_multiple_metrics_are_not_normalized():
    benchmark = Benchmark()
    benchmark.metrics = {
        "latency": {"unit": "ms", "direction": "minimize", "aggregation": "mean"},
        "accuracy": {
            "unit": "fraction",
            "direction": "maximize",
            "aggregation": "mean",
            "zero_is_failure": True,
        },
    }
    benchmark.metrics.update(
        fastest=metric(
            "Fastest", "Fastest sample", unit="ms", aggregation="min", direction="minimize", failure_score=1000
        ),
        slowest=metric(
            "Slowest", "Slowest sample", unit="ms", aggregation="max", direction="minimize", failure_score=1000
        ),
    )
    benchmark.failure_scores = {"latency": 1000, "accuracy": 0, "fastest": 1000, "slowest": 1000}

    def grade(task, result, *, timeout):
        sample = 120 + int(task.task_id)
        return dict(scores=dict(latency=sample, accuracy=0, fastest=sample, slowest=sample), artifacts=[])

    benchmark.grade = grade
    evaluator, _, _, _ = setup(benchmark=benchmark)
    report = run(evaluator, repetitions=3)
    assert report["complete"] and report["metrics"] == {
        "latency": 124.5,
        "accuracy": 0,
        "fastest": 120,
        "slowest": 129,
    }
    assert report["denominator"] == 30


def test_archive_persists_each_fact_before_grading(tmp_path):
    import json

    from corsi.contracts.models import FileState
    from corsi.substrate.evaluation.evaluation_records import EvaluationRecorder
    from corsi.substrate.storage.archive import Archive
    from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot

    snapshots = SnapshotStore(tmp_path, FileRules(lambda _: True, "all"))
    snapshot = snapshots.save(build_snapshot({"target.py": FileState(b"print(1)")}))
    archive = Archive(tmp_path, "run", snapshots={"run": snapshots})
    recorder = EvaluationRecorder(archive)
    evaluator, _, benchmark, _ = setup("val", save=recorder)
    grade = benchmark.grade

    def checked_grade(*args, **kwargs):
        paths = list(tmp_path.glob("evaluations/*/*.json"))
        assert any(json.loads(p.read_text()).get("kind") == "call" for p in paths)
        return grade(*args, **kwargs)

    benchmark.grade = checked_grade
    report = evaluator.evaluate(run_id="run", evaluation_id="eval", snapshot_id=snapshot.snapshot_id, split="val")
    reopened = Archive(tmp_path, "run", snapshots={"run": snapshots})
    record = reopened.evaluation("eval")["event"]
    final = json.loads((tmp_path / record["artifacts"][-1]["path"]).read_text())
    assert final["report"] == report
    feedback = reopened.operator_history()[0]["event"]
    assert "artifacts" not in feedback and "metadata" not in feedback


def test_gate_settings_are_fixed_per_run():
    evaluator, _, benchmark, _ = setup("val")
    baseline = run(evaluator, split="val")
    benchmark.runtime_id = "different-machine"
    assert run(evaluator, split="val")["conditions_id"] == baseline["conditions_id"]
    replacement, _, _, _ = setup("val", benchmark=benchmark)
    with pytest.raises(ValueError, match="Incomparable"):
        from corsi.contracts.evaluation import validate_comparable

        validate_comparable(baseline, run(replacement, split="val"))


def test_report_summary_cannot_claim_more_than_results():
    import copy

    from corsi.contracts.evaluation import validate_report

    evaluator, _, _, _ = setup()
    base = run(evaluator)
    for field, value in (
        ("valid", 11),
        ("coverage", 1.5),
        ("denominator", 100),
        ("complete", 1),
        ("metrics", {"score": float("nan")}),
    ):
        report = copy.deepcopy(base)
        report[field] = value
        with pytest.raises(ValueError):
            validate_report(report)


def test_output_forms_without_mandatory_trajectory():
    def check(output):
        evaluator, target, benchmark, _ = setup()
        executed = []
        payloads = []
        grade = benchmark.grade

        def execute(snapshot_id, task, *, timeout):
            executed.append((snapshot_id, task.task_id))
            return dict(output=output, elapsed=0.1, status="completed")

        def record_payload(task, result, *, timeout):
            payloads.append(result["payload"])
            return grade(task, result, timeout=timeout)

        target.execute = execute
        benchmark.grade = record_payload
        report = run(evaluator, task_ids=("0",))
        assert report["complete"] and report["valid"] == 1
        assert executed == [("snapshot", "0")]
        assert payloads == [output]
        assert report["metrics"] == {"score": 0}

    for output in (42, {"document": "artifact:sha256"}, {"answer": "yes", "trajectory": ["tool call"]}):
        check(output)


def test_no_output_candidate_failure_is_graded_without_retry():
    evaluator, target, benchmark, _ = setup()

    def execute(*args, **kwargs):
        return dict(output=None, elapsed=0.1, status="failed")

    target.execute = execute
    report = run(evaluator)
    assert report["complete"] and benchmark.calls == 10
    assert report["metrics"]["score"] == 0


def test_shared_retry_budget_between_execution_and_grading():
    evaluator, target, benchmark, _ = setup(failures=2)
    execute = target.execute
    attempts = [0]

    def transient(*args, **kwargs):
        attempts[0] += 1
        if attempts[0] == 1:
            raise AdapterError("temporary infrastructure", retryable=True)
        return execute(*args, **kwargs)

    target.execute = transient
    report = run(evaluator)
    assert report["errors"] == 1
    assert report["items"][0]["retries"] == 2
    assert report["items"][0]["failed_stage"] == "grade"


def test_no_retry_and_private_diagnostics():
    evaluator, _, _, _ = setup(failures=1)
    report = run(evaluator, recovery=Recovery(max_retries=0))
    assert report["errors"] == 1 and report["items"][0]["retries"] == 0
    feedback = operator_feedback(report)
    assert feedback["items"][0]["reason"] == "Grading failed; private grading diagnostics withheld"
    assert "service unavailable" not in str(feedback)
    assert all(c["stage"] == "execute" for c in feedback["items"][0]["calls"])


def test_repetition_and_seed_reach_target():
    evaluator, target, _, _ = setup()
    seen = []
    execute = target.execute

    def capture(snapshot_id, task, **kwargs):
        seen.append((task.repetition, task.seed))
        return execute(snapshot_id, task, **kwargs)

    target.execute = capture
    run(evaluator, task_ids=("0",), repetitions=3, seed=13)
    assert seen == [(0, 13), (1, 13), (2, 13)]


def test_recorder_retry_never_reexecutes_completed_work(tmp_path, monkeypatch):
    from corsi.substrate.evaluation.evaluation_records import EvaluationRecorder
    from corsi.substrate.storage.archive import Archive

    archive = Archive(tmp_path, "run", snapshots={})
    recorder = EvaluationRecorder(archive)
    write = archive.write_json_artifact
    calls = [0]

    def fail_once(path, fact):
        calls[0] += 1
        if calls[0] == 3:
            raise OSError("disk temporarily unavailable")
        return write(path, fact)

    monkeypatch.setattr(archive, "write_json_artifact", fail_once)
    evaluator, target, benchmark, _ = setup(save=recorder)
    with pytest.raises(OSError):
        run(evaluator)
    assert recorder.pending is not None
    recorder.retry_pending()
    assert recorder.pending is None
    assert target.calls == ["0"] and benchmark.calls == 0


def test_failure_usage_and_evidence_survive_recovery():
    evaluator, target, _, facts = setup()
    execute = target.execute
    first = [True]

    def failure_with_usage(*args, **kwargs):
        if first[0]:
            first[0] = False
            raise AdapterError(
                "connection lost",
                retryable=True,
                facts={"usage": {"tokens": 20}, "evidence": "durable-log"},
            )
        return execute(*args, **kwargs)

    target.execute = failure_with_usage
    report = run(evaluator)
    failure = report["items"][0]["calls"][0]
    assert failure["failure_facts"]["usage"]["tokens"] == 20
    assert any(f.get("call") == failure for f in facts)
    assert report["denominator"] == 10


def test_failure_scoring_mean_and_comparability():
    from corsi.contracts.evaluation import validate_comparable

    evaluator, _, benchmark, _ = setup("val", failures=3)
    original = benchmark.grade

    def grade(*args, **kwargs):
        original(*args, **kwargs)
        return dict(scores={"score": 1}, artifacts=[])

    benchmark.grade = grade
    report = run(evaluator, split="val")
    assert report["metrics"] == {"score": 0.9}
    assert report["denominator"] == 10 and report["failure_scored"] == 1
    assert report["items"][0]["score_source"] == "failure"
    assert report["items"][0]["status"] == "error" and report["warning"]
    validate_comparable(report, report)
    other_benchmark = Benchmark()
    other_benchmark.failure_scores = {"score": -1}
    other, _, _, _ = setup("val", benchmark=other_benchmark)
    with pytest.raises(ValueError, match="Incomparable"):
        validate_comparable(report, run(other, split="val"))


def test_minimized_metric_requires_explicit_failure_score():
    facts = []
    tasks = (Task("one", "one", "train", {}),)
    prepared = evaluation_prepared(Benchmark, tasks)
    prepared["conditions"]["metrics"]["score"].pop("failure_score")
    with pytest.raises(ValueError, match="Invalid metric declaration"):
        Evaluator(tasks, Target(), Benchmark(), facts.append, prepared=prepared)
    assert facts == []
    with pytest.raises(ValueError, match="failure_score"):
        prepared_benchmark(
            tasks=[Task("one", "one", "train", {})],
            public_artifacts=[],
            private_artifacts=[],
            grader_id="latency-grader",
            runtime_id="latency-runtime",
            metrics={"latency": dict(unit="s", direction="minimize", aggregation="min")},
            execution={},
            grading={},
        )
    with pytest.raises(TypeError, match="failure_score"):
        metric("Latency", "Elapsed time", unit="s", direction="minimize", aggregation="min")


def test_required_usage_cannot_be_bypassed_by_payload_marker():
    from corsi.substrate.metering.llm_meter import UsageMeter

    tasks = (Task("one", "one", "train", {}),)
    for forged_marker in (False, True):
        benchmark, bills = Benchmark(), []

        class RequiresUsage(Target):
            requires_usage = True

            def execute(self, snapshot_id, task, *, timeout, _forged=forged_marker):
                return dict(
                    status="completed",
                    elapsed=0.1,
                    answer="42",
                    output=dict(recovered_gateway_timeout=_forged, external_usage_complete=False),
                    token_usage=dict(
                        provider="test", model="offline", complete=False, usage=dict(input_tokens=5, output_tokens=2)
                    ),
                )

        evaluator = Evaluator(
            tasks,
            RequiresUsage(),
            benchmark,
            lambda fact: None,
            prepared=evaluation_prepared(benchmark, tasks),
            usage_meter=UsageMeter("run", bills.append),
        )
        report = run(evaluator)
        (item,) = report["items"]
        (call,) = item["calls"]
        assert "required external" in call["error"].lower() and call["fatal"]
        assert item["status"] == "error" and item["score_source"] == "failure"
        assert benchmark.calls == 0 and report["failure_scored"] == 1
        (bill,) = bills
        assert bill["usage"]["known_tokens"] == 7 and bill["usage"]["complete"] is False


def test_failure_rule_change_conflicts_with_saved_evaluation(tmp_path):
    from corsi.substrate.evaluation.evaluation_records import EvaluationRecorder
    from corsi.substrate.storage.archive import Archive
    from tests.unit_tests.substrate.solver_snapshot import solver_snapshot

    store, root, _ = solver_snapshot(tmp_path)
    archive = Archive(tmp_path / "run", "run", snapshots={"run": store})
    evaluator, _, benchmark, _ = setup(save=EvaluationRecorder(archive))
    evaluator.evaluate(run_id="run", evaluation_id="eval", snapshot_id=root.snapshot_id, split="train")
    benchmark.failure_scores = {"score": -1}
    replacement, _, _, _ = setup(save=EvaluationRecorder(archive), benchmark=benchmark)
    with pytest.raises(ValueError, match="identity conflicts"):
        replacement.evaluate(run_id="run", evaluation_id="eval", snapshot_id=root.snapshot_id, split="train")


def _incomplete_evaluation(tmp_path, split, *, invocation=None):
    from corsi.substrate.evaluation.evaluation_records import EvaluationRecorder
    from corsi.substrate.storage.archive import Archive
    from tests.unit_tests.substrate.solver_snapshot import solver_snapshot

    store, root, _ = solver_snapshot(tmp_path)
    archive = Archive(tmp_path / "run", "run", snapshots={"run": store})
    recorder = EvaluationRecorder(archive, invocation=invocation)
    evaluator, target, benchmark, _ = setup(split, save=recorder)
    target.requires_usage = True
    execute = target.execute
    grade_ref = archive.write_json_artifact("official/grade.json", {"score": 1})

    def target_result(snapshot_id, task, **kwargs):
        output = execute(snapshot_id, task, **kwargs)
        if task.task_id == "1":
            raise AdapterError("Unsettled model request", fatal=True, facts={"token_usage": {"complete": False}})
        return dict(output, token_usage={"complete": True})

    target.execute = target_result
    benchmark.grade = lambda *a, **kw: dict(scores={"score": 1}, artifacts=[grade_ref])
    options = dict(run_id="run", snapshot_id=root.snapshot_id, split=split)
    evaluation_id = "test-audit"
    if split in ("train", "val"):
        options["attempt_id"] = "attempt-1"
        evaluation_id = "attempt-1:train" if split == "train" else "attempt-1:candidate-val"
        archive.append(
            dict(
                kind="attempt_started",
                record_id="attempt-1:start",
                run_id="run",
                occurred_at="2026-01-01T00:00:00+00:00",
                attempt_id=options["attempt_id"],
            )
        )
    report = evaluator.evaluate(evaluation_id=evaluation_id, **options)
    assert not report["complete"] and report["valid"] == 1 and target.calls == ["0", "1"]
    return archive, options, report


@pytest.fixture
def incomplete_test(tmp_path):
    return _incomplete_evaluation(tmp_path, "test")


def test_train_recovery_keeps_graded_facts_and_completes_same_attempt(tmp_path):
    from corsi.substrate.evaluation.evaluation_records import EvaluationRecorder

    archive, options, source = _incomplete_evaluation(tmp_path, "train")
    assert [item["status"] for item in source["items"]] == ["graded", "error"] + ["not_started"] * 8
    evaluator, target, benchmark, _ = setup("train", save=EvaluationRecorder(archive))
    target.requires_usage = True
    execute = target.execute
    target.execute = lambda *args, **kwargs: dict(execute(*args, **kwargs), token_usage={"complete": True})
    request = dict(**options, evaluation_id="attempt-1:train:recovery:1", recover_from=source["evaluation_id"])

    report = evaluator.evaluate(**request)

    assert report["complete"] and report["valid"] == 10
    assert report["attempt_id"] == "attempt-1" and report["recovered_from"] == source["evaluation_id"]
    assert report["conditions"] == source["conditions"]
    assert report["items"][0] == source["items"][0]
    assert target.calls == [str(i) for i in range(1, 10)] and benchmark.calls == 9
    original = EvaluationRecorder(archive).load(source["evaluation_id"])[-1]["report"]
    assert original == source and not original["complete"]
    event = archive.evaluation(report["evaluation_id"])["event"]
    assert event["purpose"] == "train" and event["attempt_id"] == "attempt-1"
    assert event["metadata"]["recovered_from"] == source["evaluation_id"]
    assert any(ref["path"] == "official/grade.json" for ref in event["artifacts"])

    restored, restored_target, restored_benchmark, _ = setup("train", save=EvaluationRecorder(archive))
    restored_target.requires_usage = True
    assert restored.evaluate(**request) == report
    assert restored_target.calls == [] and restored_benchmark.calls == 0


def test_train_recovery_rejects_nonmatching_or_unmanaged_evaluation(tmp_path):
    from corsi.substrate.evaluation.evaluation_records import EvaluationRecorder

    for mismatch in ("attempt", "val", "manual_source"):
        work = tmp_path / mismatch
        invocation = "manual" if mismatch == "manual_source" else None
        archive, options, source = _incomplete_evaluation(work, "train", invocation=invocation)
        evaluator, target, _, _ = setup("train", save=EvaluationRecorder(archive))
        target.requires_usage = True
        request = dict(**options, evaluation_id="attempt-1:train:recovery:1", recover_from=source["evaluation_id"])
        if mismatch == "attempt":
            request["attempt_id"] = "attempt-2"
        elif mismatch == "val":
            request["split"] = "val"
        with pytest.raises(ValueError, match="Train recovery|Validation recovery cannot replace a Gate"):
            evaluator.evaluate(**request)
        assert not target.calls
        assert archive.evaluation(request["evaluation_id"]) is None


@pytest.mark.parametrize("parallelism", [1, 2])
def test_new_test_recovers_only_official_item_facts(incomplete_test, parallelism):
    from unittest.mock import Mock

    from corsi.substrate.evaluation.evaluation_records import EvaluationRecorder

    archive, options, source = incomplete_test
    evaluator, target, benchmark, _ = setup("test", save=EvaluationRecorder(archive))
    target.requires_usage = True
    execute = target.execute
    target.execute = lambda *a, **kw: dict(execute(*a, **kw), token_usage={"complete": True})
    evaluator.usage_meter = Mock()
    parallel_batches = []

    class LocalCalls:
        def run(self, stage, task, output, snapshot_id, timeout, execution_id, **options):
            if stage == "execute":
                return target.execute(snapshot_id, task, timeout=timeout)
            return benchmark.grade(task, output, timeout=timeout)

        def iterate(self, *args, **kwargs):
            yield from ()
            return self.run(*args, **kwargs)

    def parallel(factories, *, limit):
        parallel_batches.append(len(factories))
        results = []
        for factory in factories:
            with pytest.raises(StopIteration) as finished:
                next(factory())
            results.append(finished.value.value)
        return results

    evaluator.call_runner, evaluator.parallel_runner = LocalCalls(), parallel
    request = dict(
        evaluation_id="test-audit-recovered",
        recover_from=source["evaluation_id"],
        parallelism=parallelism,
        **options,
    )
    report = evaluator.evaluate(**request)
    assert report["complete"] and report["valid"] == 10
    assert report["recovered_from"] == source["evaluation_id"]
    assert report["items"][0] == source["items"][0]
    assert target.calls == [str(i) for i in range(1, 10)]
    assert benchmark.calls == 9
    assert parallel_batches == ([9] if parallelism == 2 else [])
    assert evaluator.usage_meter.record.call_count == 18
    old_facts = EvaluationRecorder(archive).load(source["evaluation_id"])
    assert old_facts[-1]["report"] == source and "recovered_from" not in source
    facts = EvaluationRecorder(archive).load(report["evaluation_id"])
    assert facts[0]["recovered_from"] == source["evaluation_id"]
    assert facts[1]["kind"] == "item" and facts[1]["item"] == source["items"][0]
    assert not any(fact.get("task_id") == "0" for fact in facts[1:])
    event = archive.evaluation(report["evaluation_id"])["event"]
    assert event["metadata"]["recovered_from"] == source["evaluation_id"]
    assert any(ref["path"] == "official/grade.json" for ref in event["artifacts"])
    assert evaluator.evaluate(**request) == report
    assert evaluator.usage_meter.record.call_count == 18
    with pytest.raises(ValueError, match="identity conflicts"):
        evaluator.evaluate(**dict(request, recover_from=None))


def test_test_recovery_resumes_after_saving_reused_item(incomplete_test, monkeypatch):
    from corsi.substrate.evaluation.evaluation_records import EvaluationRecorder

    archive, options, source = incomplete_test
    request = dict(evaluation_id="test-audit-recovered", recover_from=source["evaluation_id"], **options)
    write = archive.write_json_artifact

    def interrupted(path, fact):
        if fact["kind"] == "call_started":
            raise OSError("interrupted before next execution")
        return write(path, fact)

    with monkeypatch.context() as patch:
        patch.setattr(archive, "write_json_artifact", interrupted)
        evaluator, target, _, _ = setup("test", save=EvaluationRecorder(archive))
        target.requires_usage = True
        with pytest.raises(OSError, match="before next execution"):
            evaluator.evaluate(**request)
        assert not target.calls
    evaluator, target, _, _ = setup("test", save=EvaluationRecorder(archive))
    target.requires_usage = True
    execute = target.execute
    target.execute = lambda *a, **kw: dict(execute(*a, **kw), token_usage={"complete": True})
    with pytest.raises(ValueError, match="identity conflicts"):
        evaluator.evaluate(**dict(request, recover_from=None))
    assert not target.calls
    report = evaluator.evaluate(**request)
    assert report["complete"] and "0" not in target.calls
    facts = EvaluationRecorder(archive).load(report["evaluation_id"])
    assert sum(fact.get("item") == source["items"][0] for fact in facts) == 1


@pytest.mark.parametrize("mismatch", ["conditions", "tampered_fact"])
def test_test_recovery_rejects_invalid_source_before_dispatch(incomplete_test, mismatch):
    from corsi.substrate.evaluation.evaluation_records import EvaluationRecorder

    archive, options, source = incomplete_test
    evaluator, target, _, _ = setup("test", save=EvaluationRecorder(archive))
    target.requires_usage = True
    request = dict(evaluation_id="retry", recover_from=source["evaluation_id"], **options)
    if mismatch == "conditions":
        request["seed"] = 55
    else:
        refs = archive.evaluation(source["evaluation_id"])["event"]["artifacts"]
        (archive.directory / refs[0]["path"]).write_text("{}")
    with pytest.raises(ValueError, match="[Tt]est recovery|Artifact content changed"):
        evaluator.evaluate(**request)
    assert not target.calls
    assert archive.query(kind="evaluation_recorded")[-1]["event"]["evaluation_id"] == source["evaluation_id"]
