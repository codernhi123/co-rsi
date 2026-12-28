# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Evaluator continuation, recovery ordinals and durable report publication."""

from hashlib import sha256
from pathlib import Path

import pytest

from corsi.contracts.benchmark import AdapterError, Task
from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.dispatch.worker import ProcessExecutor
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.kernel.evaluation.evaluator import (
    Evaluator,
    Recovery,
    operator_feedback,
)
from corsi.kernel.evaluation.managed import ManagedEvaluation
from corsi.kernel.recipe import normalize_recipe
from corsi.report.reporting import read_report
from corsi.substrate.metering.llm_meter import CallContext, UsageMeter, UsageRecorder
from corsi.substrate.storage.archive import EventValidationError
from tests.support.benchmark import evaluation_prepared, prepare_benchmark
from tests.support.evaluation import Benchmark, Target
from tests.support.recipe_components import Benchmark as RecipeBenchmark
from tests.support.recipe_components import Target as RecipeTarget
from tests.unit_tests.kernel.runtime_scenarios import Target as MeteredTarget
from tests.unit_tests.kernel.runtime_scenarios import make_kernel


class Crash(BaseException):
    pass


class PublicMeteredTarget(RecipeTarget):
    metering = "external"

    def execute(self, snapshot_id, task, *, timeout):
        directory = Path(self.runtime["directory"])
        with (directory / "dispatch.log").open("a") as stream:
            stream.write(f"execute:{task.task_id}\n")
        return dict(
            super().execute(snapshot_id, task, timeout=timeout),
            token_usage=dict(
                provider="fixture",
                model="target",
                complete=True,
                call_count=1,
                usage=dict(input_tokens=4, output_tokens=2),
            ),
        )


class BadEvidenceTarget(PublicMeteredTarget):
    def execute(self, snapshot_id, task, *, timeout):
        result = super().execute(snapshot_id, task, timeout=timeout)
        name = "target-evidence.json"
        (Path(self.runtime["directory"]) / name).write_text('{"evidence": true}')
        return dict(result, artifacts=[dict(path=name, sha256="0" * 64)])


class BinaryEvidenceTarget(PublicMeteredTarget):
    def execute(self, snapshot_id, task, *, timeout):
        result = super().execute(snapshot_id, task, timeout=timeout)
        blob = b"\x00\xff"
        path = "evaluations/target-evidence.bin"
        destination = Path(self.runtime["directory"]) / path
        destination.write_bytes(blob)
        return dict(result, artifacts=[dict(path=path, sha256=sha256(blob).hexdigest())])


class PublicMeteredBenchmark(RecipeBenchmark):
    metering = "external"
    call_count = 1
    input_tokens, output_tokens = 5, 2

    @classmethod
    def create(cls, prepared, context):
        instance = super().create(prepared, context)
        instance.directory = context.directory
        return instance

    def grade(self, task, output, *, timeout):
        with (self.directory / "dispatch.log").open("a") as stream:
            stream.write(f"grade:{task.task_id}\n")
        report = super().grade(task, output, timeout=timeout)
        return dict(
            report,
            token_usage=dict(
                provider="fixture",
                model="judge",
                complete=True,
                call_count=self.call_count,
                usage=dict(input_tokens=self.input_tokens, output_tokens=self.output_tokens),
            ),
        )


class BadUsageBenchmark(PublicMeteredBenchmark):
    call_count = -1


class PreScoredTarget(PublicMeteredTarget):
    def execute(self, snapshot_id, task, *, timeout):
        result = super().execute(snapshot_id, task, timeout=timeout)
        result["score_receipt"] = dict(
            schema_version=1,
            snapshot_id=snapshot_id,
            task_id=task.task_id,
            content_id=task.content_id,
            repetition=task.repetition,
            conditions_id=self.runtime["evaluation_conditions"]["runtime_id"],
            scores={"score": 1},
            artifacts=[],
        )
        return result


class ReceiptBenchmark(PublicMeteredBenchmark):
    @classmethod
    def create(cls, prepared, context):
        instance = super().create(prepared, context)
        instance.conditions_id = prepared["conditions"]["runtime_id"]
        return instance

    def grade(self, task, output, *, timeout):
        from corsi.contracts.external_score import validate_score_receipt

        receipt = validate_score_receipt(
            output["score_receipt"], output, output["artifacts"], conditions_id=self.conditions_id, metrics={"score"}
        )
        report = super().grade(task, output, timeout=timeout)
        assert report["scores"] == receipt["scores"]
        return report


class NegativeInputBenchmark(PublicMeteredBenchmark):
    input_tokens, output_tokens = -1, 7


def public_recipe(config, base_dir, *, target="PublicMeteredTarget", benchmark="PublicMeteredBenchmark", limit=None):
    config["target"]["adapter"].update(module=__name__, name=target)
    config["evaluation"]["benchmark"].update(module=__name__, name=benchmark)
    config["loop"]["budget"]["token_limit"] = limit
    return normalize_recipe(config, base_dir=base_dir)


@pytest.mark.usefixtures("local_component_checks")
def test_external_score_survives_restart_without_reexecution(recipe_config, tmp_path, monkeypatch):
    recipe = public_recipe(recipe_config, tmp_path, target="PreScoredTarget", benchmark="ReceiptBenchmark")
    directory = tmp_path / "run"
    original = EvaluationRecorder.__call__

    def stop_after_execution(recorder, fact):
        result = original(recorder, fact)
        if fact["kind"] == "call" and fact["call"]["stage"] == "execute":
            raise Crash()
        return result

    with create_run(recipe, run_dir=directory) as run:
        root_id = run.root_id
        with monkeypatch.context() as patcher:
            patcher.setattr(EvaluationRecorder, "__call__", stop_after_execution)
            with pytest.raises(Crash):
                run.evaluate(root_id, "val", evaluation_id="external-score")
    assert (directory / "dispatch.log").read_text().splitlines() == ["execute:val"]
    with resume_run(directory) as run:
        report = run.evaluate(root_id, "val", evaluation_id="external-score")
    assert report["valid"] == 1 and report["failure_scored"] == 0
    assert report["metrics"] == {"score": 1}
    assert (directory / "dispatch.log").read_text().splitlines() == ["execute:val", "grade:val"]


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.parametrize("boundary", ["execute_billed", "grade_receipt"])
def test_public_evaluation_recovers_same_id_after_budget_is_spent(recipe_config, tmp_path, monkeypatch, boundary):
    limit = 6 if boundary == "execute_billed" else 7
    recipe = public_recipe(recipe_config, tmp_path, limit=limit)
    directory = tmp_path / "run"
    evaluation_id = "manual-budget-recovery"
    save_usage, save_evaluation = UsageRecorder.__call__, EvaluationRecorder.__call__
    observed = {}

    with create_run(recipe, run_dir=directory) as run:
        root = run.root_id

        def stop_after_billing(recorder, fact):
            save_usage(recorder, fact)
            if fact["context"]["purpose"] == "target_usage":
                raise Crash()

        def stop_after_grade(recorder, fact):
            if fact["kind"] == "call" and fact["call"]["stage"] == "grade":
                receipt = fact["call"]["execution"]
                assert receipt["method"] == "grade" and receipt["returncode"] == 0
                observed["grade_receipt_id"] = receipt["execution_id"]
                run_id = recorder.archive.run_id
                run._kernel.meter.record(
                    "parallel-worker",
                    CallContext(run_id, "worker_usage", "optimize"),
                    dict(input_tokens=1, output_tokens=0),
                    provider="fixture",
                    model="worker",
                )
                raise Crash()
            return save_evaluation(recorder, fact)

        with monkeypatch.context() as patcher:
            if boundary == "execute_billed":
                patcher.setattr(UsageRecorder, "__call__", stop_after_billing)
            else:
                patcher.setattr(EvaluationRecorder, "__call__", stop_after_grade)
            with pytest.raises(Crash):
                run.evaluate(root, "val", evaluation_id=evaluation_id)
        archive = run._kernel.archive
        original_bills = UsageRecorder(archive).facts()
        assert sum(row["usage"]["known_tokens"] for row in original_bills) == limit
        stored = EvaluationRecorder(archive).load(evaluation_id)
        assert [row["call"]["stage"] for row in stored if row["kind"] == "call"] == ["execute"]
        assert not any(row["kind"] in ("item", "report") for row in stored)
        assert archive.evaluation(evaluation_id) is None

    log = directory / "dispatch.log"
    expected_launches = ["execute:val"]
    if boundary == "grade_receipt":
        expected_launches.append("grade:val")
    assert log.read_text().splitlines() == expected_launches

    with resume_run(directory) as run:
        report = run.evaluate(root, "val", evaluation_id=evaluation_id)
        ledger = UsageRecorder(run._kernel.archive)
        bills = ledger.facts()
        assert bills[: len(original_bills)] == original_bills
        (item,) = report["items"]
        if boundary == "execute_billed":
            assert item["status"] == "cancelled" and item["score_source"] == "failure"
            assert report["metrics"] == {"score": 0} and report["failure_scored"] == 1
            assert [call["stage"] for call in item["calls"]] == ["execute"]
            assert bills == original_bills
        else:
            assert item["status"] == "graded" and item["score_source"] == "graded"
            assert report["metrics"] == {"score": 1} and report["failure_scored"] == 0
            assert item["calls"][-1]["execution"]["execution_id"] == observed["grade_receipt_id"]
            (grade_bill,) = bills[len(original_bills) :]
            assert grade_bill["context"]["purpose"] == "grading_usage"
            assert grade_bill["usage"]["known_tokens"] == 7 and grade_bill["usage"]["complete"]
        assert run._kernel.archive.evaluation(evaluation_id) is not None
        assert run.evaluate(root, "val", evaluation_id=evaluation_id) == report
        assert ledger.facts() == bills and log.read_text().splitlines() == expected_launches


@pytest.mark.usefixtures("local_component_checks")
@pytest.mark.parametrize(
    "benchmark,expected_calls",
    [
        ("BadUsageBenchmark", None),
        ("NegativeInputBenchmark", 1),
    ],
)
def test_invalid_grading_usage_preserves_known_tokens_and_failure_through_resume(
    recipe_config,
    tmp_path,
    benchmark,
    expected_calls,
):
    recipe = public_recipe(recipe_config, tmp_path, benchmark=benchmark)
    directory = tmp_path / "run"
    evaluation_id = "invalid-judge-usage"
    with create_run(recipe, run_dir=directory) as run:
        root = run.root_id
        report = run.evaluate(root, "val", evaluation_id=evaluation_id)
        (item,) = report["items"]
        assert item["status"] == "error" and item["score_source"] == "failure"
        assert report["metrics"] == {"score": 0} and report["failure_scored"] == 1
        assert "invalid grade usage receipt" in item["calls"][-1]["error"].lower()
        bills = UsageRecorder(run._kernel.archive).facts()
        (judge,) = [bill for bill in bills if bill["context"]["purpose"] == "grading_usage"]
        assert judge["usage"]["known_tokens"] == 7 and judge["usage"]["complete"] is False
        assert judge["call_count"] == expected_calls
        if benchmark == "NegativeInputBenchmark":
            assert judge["usage"]["input_tokens"] is None and judge["usage"]["output_tokens"] == 7
    with resume_run(directory) as run:
        assert run.evaluate(root, "val", evaluation_id=evaluation_id) == report
        assert UsageRecorder(run._kernel.archive).facts() == bills
    assert (directory / "dispatch.log").read_text().splitlines() == ["execute:val", "grade:val"]


@pytest.mark.usefixtures("local_component_checks")
def test_invalid_target_evidence_cannot_launch_grader(recipe_config, tmp_path):
    recipe = public_recipe(recipe_config, tmp_path, target="BadEvidenceTarget")
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        report = run.evaluate(run.root_id, "val", evaluation_id="bad-target-evidence")
        (item,) = report["items"]
        assert item["status"] == "error" and item["score_source"] == "failure"
        (call,) = item["calls"]
        assert call["stage"] == "execute" and "digest" in call["error"].lower()
        assert call["failure_facts"]["output"] == 1
        assert report["metrics"] == {"score": 0}
    assert (directory / "dispatch.log").read_text().splitlines() == ["execute:val"]
    public = read_report(directory)
    (recorded,) = public["evaluations"]
    assert public["complete_read"] and recorded["evaluation_id"] == "bad-target-evidence"
    assert recorded["metrics"] == {"score": 0} and recorded["failure_scored"] == 1


@pytest.mark.usefixtures("local_component_checks")
def test_evaluation_report_is_distinct_from_binary_target_evidence(recipe_config, tmp_path):
    recipe = public_recipe(recipe_config, tmp_path, target="BinaryEvidenceTarget")
    directory = tmp_path / "run"
    with create_run(recipe, run_dir=directory) as run:
        report = run.evaluate(run.root_id, "val", evaluation_id="binary-evidence")
        event = run._kernel.archive.evaluation("binary-evidence")["event"]
        assert event["artifacts"][-1] == dict(
            path="evaluations/target-evidence.bin",
            sha256=sha256(b"\x00\xff").hexdigest(),
        )
        assert event["metadata"]["report_path"] != event["artifacts"][-1]["path"]
        assert report["metrics"] == {"score": 1}
    (recorded,) = read_report(directory)["evaluations"]
    assert recorded["evaluation_id"] == "binary-evidence" and recorded["valid"] == 1
    assert recorded["conditions"]["primary_metric"] == "score"


@pytest.mark.usefixtures("local_component_checks")
def test_completed_audit_rejects_another_snapshot_for_the_same_id(recipe_config, tmp_path):
    recipe = public_recipe(recipe_config, tmp_path)
    directory = tmp_path / "run"
    evaluation_id = "same-audit-id"
    with create_run(recipe, run_dir=directory) as run:
        root, candidate = run.run()["versions"]
        assert root != candidate
        audit = run.audit(candidate, evaluation_id=evaluation_id)
        assert audit["complete"] and audit["snapshot_id"] == candidate and audit["split"] == "test"
    log = directory / "dispatch.log"
    launches = log.read_bytes()
    with resume_run(directory) as run:
        ledger = UsageRecorder(run._kernel.archive)
        bills = ledger.facts()
        assert run.audit(candidate, evaluation_id=evaluation_id) == audit
        with pytest.raises(ValueError, match="identity conflicts"):
            run.audit(root, evaluation_id=evaluation_id)
        assert ledger.facts() == bills and log.read_bytes() == launches


class InterruptRecorder(EvaluationRecorder):
    def __init__(self, archive, interrupt):
        super().__init__(archive)
        self.interrupt = interrupt

    def __call__(self, fact):
        super().__call__(fact)
        if self.interrupt(fact):
            raise Crash()


class MeteredGrader(Benchmark):
    # This fixture tests settlement/recovery, not interpreter startup deadlines.
    grading_timeout = 10

    def __init__(self, log):
        super().__init__()
        self.log = Path(log)

    def grade(self, task, output, *, timeout):
        assert output["snapshot_id"] and output["task_id"] == task.task_id
        with self.log.open("a") as stream:
            stream.write(f"grade:{task.task_id}\n")
        return dict(
            scores={"score": 1},
            artifacts=[],
            token_usage=dict(
                provider="fixture",
                model="judge",
                complete=True,
                call_count=1,
                usage=dict(input_tokens=5, output_tokens=2),
            ),
        )


@pytest.mark.parametrize("boundary", ["grade_receipt", "grade_committed"])
def test_recovers_ended_grade_and_settles_original_bills_once(tmp_path, boundary):
    kernel, root = make_kernel(tmp_path)
    archive = kernel.archive
    tasks = (Task("one", "content", "train", {}),)
    prepared = evaluation_prepared(MeteredGrader, tasks, mode="external")
    runtime = dict(directory=str(archive.directory), run_id="run", root_id=root.snapshot_id)
    log = tmp_path / "dispatch.log"

    class StopAtGrade(EvaluationRecorder):
        def __call__(self, fact):
            if boundary == "grade_receipt" and (fact["kind"] == "call" and fact["call"]["stage"] == "grade"):
                raise Crash()
            if boundary == "grade_committed" and fact["kind"] == "item":
                raise Crash()
            return super().__call__(fact)

    def run(recorder):
        runner = ManagedEvaluation(
            ProcessExecutor(archive.directory / "executions"),
            dict(module=MeteredTarget.__module__, name="Target", config=dict(log=str(log))),
            dict(module=__name__, name="MeteredGrader", config=dict(log=str(log)), prepared=prepared, runtime=runtime),
        )
        ledger = UsageRecorder(archive)
        meter = UsageMeter("run", ledger, token_limit=12)
        meter.restore(ledger.facts())
        evaluator = Evaluator(
            tasks,
            runner.target,
            runner.benchmark,
            recorder,
            prepared=prepared,
            call_runner=runner,
            usage_meter=meter,
        )
        return evaluate(evaluator, root)

    with pytest.raises(Crash):
        run(StopAtGrade(archive))
    ledger, recorder = UsageRecorder(archive), EvaluationRecorder(archive)
    assert log.read_text().splitlines() == ["execute:one", "grade:one"]
    existing = ledger.facts()
    assert [row["context"]["purpose"] for row in existing] == (
        ["target_usage"] if boundary == "grade_receipt" else ["target_usage", "grading_usage"]
    )
    (grade_start,) = [row for row in recorder.load("eval") if row["kind"] == "call_started" and row["stage"] == "grade"]
    archive.reload()
    report = run(recorder)
    assert report["valid"] == 1 and report["failure_scored"] == 0
    assert report["metrics"] == {"score": 1}
    assert report["items"][0]["status"] == "graded"
    assert log.read_text().splitlines() == ["execute:one", "grade:one"]
    bills = ledger.facts()
    assert bills[: len(existing)] == existing
    assert [(row["context"]["purpose"], row["usage"]["known_tokens"]) for row in bills] == [
        ("target_usage", 5),
        ("grading_usage", 7),
    ]
    assert all(row["usage"]["complete"] for row in bills)
    assert bills[1]["provider"] == "fixture" and bills[1]["model"] == "judge"
    assert bills[1]["call_count"] == 1
    assert len({row["call_id"] for row in bills}) == 2
    assert [row for row in recorder.load("eval") if row["kind"] == "call_started" and row["stage"] == "grade"] == [
        grade_start
    ]
    assert run(recorder) == report and ledger.facts() == bills
    assert log.read_text().splitlines() == ["execute:one", "grade:one"]


def make_evaluator(archive, target, benchmark, recorder=None, **kwargs):
    tasks = (Task("a", "v1", "train", {}), Task("b", "v1", "train", {}))
    return Evaluator(
        tasks,
        target,
        benchmark,
        recorder or EvaluationRecorder(archive),
        prepared=evaluation_prepared(benchmark, tasks),
        **kwargs,
    )


def evaluate(evaluator, root, **kwargs):
    return evaluator.evaluate(run_id="run", evaluation_id="eval", snapshot_id=root.snapshot_id, split="train", **kwargs)


@pytest.mark.parametrize("failure_kind", ["model_call_budget", "execution_timeout"])
def test_train_recovery_keeps_scored_execution_failure(tmp_path, failure_kind):
    kernel, root = make_kernel(tmp_path)
    target = Target()
    target.requires_usage = True
    setattr(target, f"score_on_{failure_kind}", True)
    dispatches = []
    options = dict(
        run_id="run", snapshot_id=root.snapshot_id, split="train", attempt_id="attempt-0", recovery=Recovery(1)
    )
    kernel.journal.event("attempt-0:started", "attempt_started", attempt_id="attempt-0")
    usage = dict(
        provider="fixture", model="target", complete=True, call_count=1, usage=dict(input_tokens=1, output_tokens=1)
    )
    retryable_timeout = failure_kind == "execution_timeout"

    def execute(snapshot_id, task, *, timeout):
        dispatches.append(task.task_id)
        if task.task_id == "a":
            raise AdapterError(
                failure_kind, retryable=retryable_timeout, facts=dict(task_failure_kind=failure_kind, token_usage=usage)
            )
        if dispatches.count("b") == 1:
            raise AdapterError("Unrelated facility error", fatal=True)
        return dict(status="completed", output=task.public_input, elapsed=0.1, token_usage=usage)

    target.execute = execute
    source_id = "attempt-0:train"
    original = make_evaluator(kernel.archive, target, Benchmark(), sleep=lambda _: None).evaluate(
        evaluation_id=source_id, **options
    )
    assert not original["complete"] and original["failure_scored"] == 2
    assert original["items"][0]["failure_kind"] == failure_kind
    recovered = make_evaluator(kernel.archive, target, Benchmark()).evaluate(
        evaluation_id="attempt-0:train:recovery:1", recover_from=source_id, **options
    )
    assert dispatches == ["a"] * (2 if retryable_timeout else 1) + ["b", "b"]
    assert recovered["complete"] and recovered["failure_scored"] == 1
    assert recovered["items"][0] == original["items"][0]


def test_resume_uses_saved_output_and_completed_items(tmp_path):
    kernel, root = make_kernel(tmp_path)
    archive = kernel.archive
    target, benchmark = Target(), Benchmark()
    recorder = InterruptRecorder(archive, lambda fact: fact["kind"] == "call")
    with pytest.raises(Crash):
        evaluate(make_evaluator(archive, target, benchmark, recorder), root)
    archive.reload()
    assert target.calls == ["a"] and benchmark.calls == 0

    recorder = InterruptRecorder(archive, lambda fact: fact["kind"] == "item")
    with pytest.raises(Crash):
        evaluate(make_evaluator(archive, target, benchmark, recorder), root)
    archive.reload()
    assert target.calls == ["a"] and benchmark.calls == 1

    report = evaluate(make_evaluator(kernel.archive, target, benchmark), root)
    assert report["complete"] and report["valid"] == 2
    assert target.calls == ["a", "b"] and benchmark.calls == 2
    before = kernel.archive.history()
    assert evaluate(make_evaluator(kernel.archive, target, benchmark), root) == report
    assert kernel.archive.history() == before
    with pytest.raises(ValueError, match="identity conflicts"):
        evaluate(make_evaluator(kernel.archive, target, benchmark), root, repetitions=2)


def test_swebench_resume_preserves_grades_and_backs_off_after_gateway_failure(tmp_path):
    kernel, root = make_kernel(tmp_path)
    calls, waits = [], []

    class RetryingTarget:
        metering = "external"
        execution_timeout = 120
        retry_safe = False
        requires_usage = True
        allow_failure_scores = False
        usage_metric = None
        usage_provider = "fixture"
        usage_model = "fixture"

        def execute(self, snapshot_id, task, *, timeout):
            return self.execute_with_recovery(snapshot_id, task, timeout=timeout, previous_failures=[])

        def execute_with_recovery(self, snapshot_id, task, *, timeout, previous_failures):
            del snapshot_id, timeout
            calls.append(task.task_id)
            if task.task_id == "b" and calls.count("b") <= 2:
                wait = (15, 45, 120)[min(len(previous_failures), 2)]
                facts = dict(
                    status="failed",
                    output=dict(failure_kind="transient", error="gateway failed"),
                    artifacts=[],
                    elapsed=0.1,
                    token_usage=dict(
                        provider="fixture",
                        model="fixture",
                        complete=False,
                        usage=dict(input_tokens=0, output_tokens=0),
                        granularity="aggregate",
                        call_count=0,
                    ),
                )
                raise AdapterError("gateway failed", retryable=True, wait=wait, facts=facts)
            return dict(
                status="completed",
                output=dict(answer="answer"),
                answer="answer",
                artifacts=[],
                elapsed=0.1,
                token_usage=dict(
                    provider="fixture",
                    model="fixture",
                    complete=True,
                    usage=dict(input_tokens=2, output_tokens=1),
                    granularity="aggregate",
                    call_count=1,
                ),
            )

    target = RetryingTarget()
    target.execution = {"workspace": {"kind": "git"}, "result": {"kind": "text"}}
    workspace = {"workspace": dict(base_commit="a" * 40, artifact=dict(key="b" * 64, sha256="c" * 64))}
    tasks = tuple(Task(key, key, "val", dict(prompt=key), execution_input=workspace) for key in "ab")
    benchmark = Benchmark()
    prepared = prepare_benchmark(benchmark, tasks, execution=target.execution)
    prepared["conditions"]["grading_metering"] = dict(mode="none", no_model=False)
    options = dict(
        run_id="run", evaluation_id="val", snapshot_id=root.snapshot_id, split="val", recovery=Recovery(max_retries=2)
    )

    def run(recorder, now):
        return Evaluator(
            tasks,
            target,
            benchmark,
            recorder,
            prepared=prepared,
            wall_clock=lambda: now,
            sleep=waits.append,
            jitter=lambda *_: 0,
        ).evaluate(**options)

    recorder = InterruptRecorder(kernel.archive, lambda fact: fact["kind"] == "recovery")
    with pytest.raises(Crash):
        run(recorder, 100)
    assert calls == ["a", "b"] and benchmark.calls == 1 and waits == []
    kernel.archive.reload()
    recorder = EvaluationRecorder(kernel.archive)
    report = run(recorder, 105)
    assert report["complete"] and report["valid"] == 2
    assert calls == ["a", "b", "b", "b"] and benchmark.calls == 2
    assert waits == [10, 45]
    assert [fact["wait"] for fact in recorder.load("val") if fact["kind"] == "recovery"] == [15, 45]


class NoLaunch:
    def __init__(self):
        self.calls = []

    @staticmethod
    def recover(execution_id):
        raise AdapterError("Not launched", retryable=True)

    def run(self, stage, task, output, snapshot_id, timeout, execution_id, *, deadline=None):
        self.calls.append(execution_id)
        raise AssertionError("All recovery slots should have been consumed before restart")


def test_repeated_interruptions_consume_persisted_retry_allowance(tmp_path):
    kernel, root = make_kernel(tmp_path)
    runner, target, benchmark = NoLaunch(), Target(), Benchmark()
    options = dict(recovery=Recovery(max_retries=2, initial_delay=0, max_delay=0))
    for _ in range(3):  # test-lint: allow-loop (consumes persisted retry allowance across restarts)
        recorder = InterruptRecorder(kernel.archive, lambda f: f["kind"] == "call_started")
        with pytest.raises(Crash):
            evaluate(
                make_evaluator(kernel.archive, target, benchmark, recorder, call_runner=runner),
                root,
                **options,
            )
        kernel.archive.reload()
    recorder = InterruptRecorder(kernel.archive, lambda f: f["kind"] == "item")
    with pytest.raises(Crash):
        evaluate(
            make_evaluator(kernel.archive, target, benchmark, recorder, call_runner=runner),
            root,
            **options,
        )
    facts = EvaluationRecorder(kernel.archive).load("eval")
    item = facts[-1]["item"]
    assert item["status"] == "error" and item["retries"] == 2
    assert [f["ordinal"] for f in facts if f["kind"] == "call_started"] == [0, 1, 2]
    assert runner.calls == [] and target.calls == []


def test_fixed_evaluation_deadline_counts_downtime(tmp_path):
    kernel, root = make_kernel(tmp_path)
    target, benchmark, now = Target(), Benchmark(), [100.0]
    recorder = InterruptRecorder(kernel.archive, lambda f: f["kind"] == "call")
    with pytest.raises(Crash):
        evaluate(
            make_evaluator(kernel.archive, target, benchmark, recorder, wall_clock=lambda: now[0]),
            root,
            total_timeout=5,
        )
    now[0] = 106
    report = evaluate(
        make_evaluator(kernel.archive, target, benchmark, wall_clock=lambda: now[0]),
        root,
        total_timeout=5,
    )
    assert report["deadline_epoch"] == 105 and report["elapsed"] == 6
    assert target.calls == ["a"] and benchmark.calls == 0
    assert report["complete"] and report["not_started"] == 1
    assert report["failure_scored"] == 2 and report["coverage"] == 0


def test_terminal_evaluation_remains_failed_after_restart(tmp_path):
    kernel, root = make_kernel(tmp_path)
    target, benchmark = Target(), Benchmark(failures=100)
    options = dict(recovery=Recovery(max_retries=0))
    failed = evaluate(make_evaluator(kernel.archive, target, benchmark), root, **options)
    benchmark.failures = 0
    assert evaluate(make_evaluator(kernel.archive, target, benchmark), root, **options) == failed
    assert benchmark.calls == 2 and target.calls == ["a", "b"]


class EvidenceBenchmark(Benchmark):
    def __init__(self, artifact):
        super().__init__()
        self.artifact = artifact

    def grade(self, task, output, *, timeout):
        return dict(super().grade(task, output, timeout=timeout), artifacts=[self.artifact])


@pytest.mark.parametrize("boundary", ["grade", "report"])
def test_grading_evidence_survives_resume_and_stays_out_of_feedback(tmp_path, boundary):
    kernel, root = make_kernel(tmp_path)
    artifact = kernel.archive.write_json_artifact("reference.json", dict(answer="private"))
    target, benchmark = Target(), EvidenceBenchmark(artifact)
    recorder = InterruptRecorder(
        kernel.archive,
        lambda f: (
            f["kind"] == "report" if boundary == "report" else (f["kind"] == "call" and f["call"]["stage"] == "grade")
        ),
    )
    with pytest.raises(Crash):
        evaluate(make_evaluator(kernel.archive, target, benchmark, recorder), root)
    kernel.archive.reload()
    report = evaluate(make_evaluator(kernel.archive, target, benchmark), root)
    assert benchmark.calls == 2 and target.calls == ["a", "b"]
    assert report["complete"] and report["metrics"] == {"score": 0}
    refs = kernel.archive.evaluation("eval")["event"]["artifacts"]
    assert refs.count(artifact) == 1
    for item in report["items"]:
        assert item["calls"][-1]["result"]["artifacts"] == [artifact]
    leaked = [
        split
        for split in ("train", "val", "test")
        if "reference.json" in str(operator_feedback(dict(report, split=split)))
    ]
    assert not leaked
    before = kernel.archive.history()
    reopened = make_evaluator(kernel.archive, target, benchmark)
    assert evaluate(reopened, root) == report
    assert kernel.archive.history() == before
    if boundary == "report":
        assert report["valid"] == 2
        with pytest.raises(ValueError, match="identity conflicts"):
            evaluate(reopened, root, repetitions=2)
        assert kernel.archive.history() == before


@pytest.mark.parametrize("damage", ["changed", "missing", "wrong_digest"])
def test_grading_artifact_integrity_blocks_formal_report(tmp_path, damage):
    kernel, root = make_kernel(tmp_path / damage)
    artifact = kernel.archive.write_json_artifact("reference.json", dict(answer="private"))
    path = kernel.archive.directory / artifact["path"]
    original = path.read_bytes()
    target, benchmark = Target(), EvidenceBenchmark(artifact)
    if damage == "changed":
        path.write_bytes(b"changed")
    elif damage == "missing":
        path.unlink()
    else:
        artifact["sha256"] = "0" * 64
    recorder = EvaluationRecorder(kernel.archive)
    with pytest.raises(EventValidationError, match="Artifact|artifact"):
        evaluate(make_evaluator(kernel.archive, target, benchmark, recorder), root)
    assert kernel.archive.evaluation("eval") is None
    assert target.calls == ["a", "b"] and benchmark.calls == 2
    if damage != "wrong_digest":
        path.write_bytes(original)
        recorder.retry_pending()
        assert kernel.archive.evaluation("eval") is not None
        assert target.calls == ["a", "b"] and benchmark.calls == 2


def test_malformed_grading_reference_is_failure_scored_before_report(tmp_path):
    kernel, root = make_kernel(tmp_path)
    artifact = kernel.archive.write_json_artifact("reference.json", dict(answer="private"))
    target, benchmark = Target(), EvidenceBenchmark(dict(artifact, sha256="invalid"))
    report = evaluate(make_evaluator(kernel.archive, target, benchmark), root)
    assert report["valid"] == 0 and report["failure_scored"] == 2
    assert all(
        item["status"] == "error" and "artifact" in item["calls"][-1]["error"].lower() for item in report["items"]
    )
    assert artifact not in kernel.archive.evaluation("eval")["event"]["artifacts"]
    assert target.calls == ["a", "b"] and benchmark.calls == 2
