# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reading views separate configured scope from complete, authoritative results."""

import csv
import io
import json
import sys
from pathlib import Path

import pytest

from corsi.application import experiment_run as workflow
from corsi.contracts.benchmark import metric, observed_tokens
from corsi.contracts.evaluation import validate_report
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.kernel.state.journal import Journal
from corsi.report import publication as output
from corsi.report.reading import console
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.unit_tests.reports.pair_conditions import commit_preparation, config, prepared, score_conditions

pytestmark = pytest.mark.unit


@pytest.fixture
def directory(tmp_path):
    root = prepared(tmp_path / "experiment", config(attempts=1), commit=False)
    (root / "run").mkdir()
    (root / "run/archive.jsonl").write_text("test report boundary")
    return root


@pytest.fixture
def report():
    conditions = score_conditions()
    conditions["metrics"]["tokens"] = dict(observed_tokens(), visibility="detail")
    return dict(
        status="stopped",
        reason="attempt_limit",
        complete_read=True,
        root_id="root",
        selected_version="child",
        task_counts=dict(train=4, val=4, test=8),
        attempts=[
            dict(
                attempt_id="attempt-0",
                terminal=dict(
                    event=dict(
                        status="promoted",
                        reason="quality improved",
                        parent=dict(snapshot_id="root"),
                        candidate=dict(snapshot_id="child"),
                    )
                ),
            )
        ],
        evaluations=[
            dict(
                evaluation_id="baseline",
                snapshot_id="root",
                split="val",
                complete=True,
                coverage=1,
                planned=4,
                valid=4,
                conditions=conditions,
                metrics=dict(correct=0.5, f1=0.75, tokens=100),
            ),
            dict(
                evaluation_id="test-audit",
                snapshot_id="child",
                split="test",
                complete=True,
                coverage=1,
                planned=8,
                valid=8,
                conditions=conditions,
                metrics=dict(correct=0.75, f1=0.9, tokens=110),
            ),
        ],
        usage=dict(
            known_calls=12,
            known_tokens=1320,
            incomplete_usage=0,
            unknown_call_counts=0,
            incomplete_cost=12,
        ),
        usage_context=dict(deterministic_grading_records=0, incomplete_cost=12),
    )


def test_views_show_configured_scope_and_actual_results_without_mutating_run(directory, report, monkeypatch):
    monkeypatch.setattr(output, "read_report", lambda _: report)
    before = {p.name: p.read_bytes() for p in (directory / "run").iterdir()}
    result = output.summarize(directory)
    assert result["final_complete"] and result["metrics"]["correct"] == 0.75
    entry = (directory / "README.md").read_text()
    summary = (directory / "reports/summary.md").read_text()
    assert "已准备题量 4/4/8" in entry and "实际记录 1 次，晋升 1 次" in entry
    assert "Hard=75.00%" in entry and "1320" in entry and "费用记录不完整" in entry
    assert "../README.md" in summary and "Hard=" not in summary
    assert "初始验证（Validation）" in entry and "test-audit" not in entry
    rows = list(csv.DictReader(io.StringIO((directory / "reports/evaluations.csv").read_text())))
    assert rows[-1]["split"] == "test" and float(rows[-1]["correct"]) == 0.75
    assert json.loads((directory / "reports/report.json").read_text()) == report
    assert {p.name: p.read_bytes() for p in (directory / "run").iterdir()} == before


def test_available_pool_is_distinct_from_configured_sample_and_private_members(directory, report, monkeypatch):
    dataset = directory / "input/dataset"
    dataset.mkdir(parents=True)
    (dataset / "manifest.json").write_text(
        json.dumps(
            dict(
                native_roles=dict(train="train", val="dev", test="test"),
                source=dict(counts=dict(train=150, dev=150, test=300)),
                eligible_counts=dict(train=16, val=10, test=271),
                members=dict(train=["PRIVATE_MEMBER_ID"]),
            )
        )
    )
    monkeypatch.setattr(output, "read_report", lambda _: report)
    output.summarize(directory)
    text = (directory / "README.md").read_text()
    assert "4 / 4 / 8" in text and "150 / 150 / 300" in text and "16 / 10 / 271" in text
    assert "PRIVATE_MEMBER_ID" not in text


def test_swebench_summary_uses_committed_counts_without_opening_the_private_manifest(directory, report, monkeypatch):
    meta = output.metadata(directory)
    meta["experiment"]["config"]["benchmark"] = dict(use="swebench", config=dict(source="swebench_lite_v1"))
    output.publish(directory, "reports/experiment.json", json.dumps(meta))
    manifest = "input/dataset/manifest.json"
    output.publish(directory, manifest, '[{"split": "train", "instance": {"patch": "private"}}]')
    read = output.read_regular

    def public_inputs_only(root, relative):
        assert relative != manifest
        return read(root, relative)

    monkeypatch.setattr(output, "read_regular", public_inputs_only)
    monkeypatch.setattr(output, "read_report", lambda _: report)
    output.summarize(directory)

    summary = (directory / "README.md").read_text()
    assert "swebench" in summary
    assert "已准备题量 4/4/8" in summary
    assert "输入清单格式无法识别" not in summary


@pytest.mark.parametrize("condition", ["missing", "incomplete"])
def test_missing_or_incomplete_final_is_not_a_zero_score(directory, report, monkeypatch, condition):
    if condition == "missing":
        report["evaluations"].pop()
    else:
        report["evaluations"][-1].update(complete=False, coverage=0.5, metrics=dict(correct=0))
    monkeypatch.setattr(output, "read_report", lambda _: report)
    result = output.summarize(directory)
    assert result["metrics"] is None and not result["final_complete"]
    assert "暂无完整最终成绩（不记为零分）" in (directory / "README.md").read_text()
    if condition == "incomplete":
        rows = list(csv.DictReader(io.StringIO((directory / "reports/evaluations.csv").read_text())))
        assert rows[-1]["correct"] == ""


def test_redaction_markup_and_csv_formula_strings(directory, report, monkeypatch):
    secret = "private-output-test-key"
    monkeypatch.setenv("CORSI_OUTPUT_API_KEY", secret)
    report["attempts"][0]["terminal"]["event"]["reason"] = "=SUM(1,2)|<script>" + secret
    monkeypatch.setattr(output, "read_report", lambda _: report)
    output.summarize(directory)
    summary = (directory / "README.md").read_text()
    assert secret not in summary and "&lt;script&gt;" in summary and "\\|" in summary
    rows = list(csv.DictReader(io.StringIO((directory / "reports/attempts.csv").read_text())))
    assert rows[0]["reason"].startswith("'=SUM")
    with workflow.stage(directory, "test"):
        sys.stdout.write(secret[:7])  # noqa: TID251 -- exercise split writes
        sys.stdout.write(secret[7:] + "\n")  # noqa: TID251 -- exercise split writes
    assert secret not in (directory / "logs/test.log").read_text()


def test_unreadable_archive_still_has_reading_entry(directory, monkeypatch):
    def corrupt(_):
        raise RuntimeError("archive checksum mismatch")

    monkeypatch.setattr(output, "read_report", corrupt)
    result = output.summarize(directory)
    assert result["status"] == "unreadable" and not result["final_complete"]
    assert "无法完整读取" in (directory / "README.md").read_text()


def test_export_ownership_and_batch_only_recognizes_new_experiments(tmp_path, report, monkeypatch):
    batch = tmp_path / "batch"
    experiment = prepared(batch / "experiments/QA test", config(), commit=False)
    (batch / "experiments/legacy").mkdir()
    output.summarize(experiment)
    with output.owner(experiment, "reports/.write.lock"):
        with pytest.raises(ValueError, match="busy"):
            output.summarize(experiment)
    result = output.batch_index(batch)
    assert result["experiments"] == 1 and result["model_calls"] == 0
    assert "QA%20test/README.md" in (batch / "README.md").read_text()
    assert (batch / "experiments/legacy").is_dir()
    (batch / "README.md").write_text("manually maintained")
    result = output.batch_index(batch)
    assert (batch / "README.md").read_text() == "manually maintained"
    assert Path(result["readme"]).name == "EXPERIMENTS.md"
    assert (batch / "EXPERIMENTS.md").is_file()


def test_batch_preserves_metric_protocol(tmp_path, report, monkeypatch):
    label, has_f1 = "Accuracy", False
    batch = tmp_path / "batch"
    experiment = prepared(batch / "experiments/test", config(), commit=False)
    (experiment / "run").mkdir()
    (experiment / "run/archive.jsonl").write_text("report boundary")
    final = report["evaluations"][-1]
    final["conditions"]["metrics"]["correct"] = metric(label, "From the archive", failure_score=0)
    if not has_f1:
        final["metrics"].pop("f1")
        final["conditions"]["metrics"].pop("f1")
    monkeypatch.setattr(output, "read_report", lambda _: report)
    output.batch_index(batch)
    text = (batch / "README.md").read_text()
    assert f"{label}=75.00%" in text
    assert ("F1=" in text) == has_f1
    if label != "EM":
        assert "EM=" not in text


@pytest.mark.parametrize(
    "policy", ["require_all_attempted", "score_on_model_call_budget", "score_on_execution_timeout"]
)
def test_failure_scored_final_shows_fixed_denominator(directory, report, monkeypatch, policy):
    report.update(reason="evaluation_only", mode="frozen_evaluation")
    report["evaluations"][-1].update(
        coverage=0.5,
        valid=4,
        failure_scored=4,
        denominator=8,
        conditions=dict(report["evaluations"][-1]["conditions"], **{policy: True}),
    )
    monkeypatch.setattr(output, "read_report", lambda _: report)
    result = output.summarize(directory)
    assert result["final_complete"] and result["metrics"]["correct"] == 0.75
    summary = (directory / "README.md").read_text()
    assert "失败计分 4" in summary and "评分分母 8" in summary
    rows = list(csv.DictReader(io.StringIO((directory / "reports/evaluations.csv").read_text())))
    assert rows[-1]["denominator"] == "8" and rows[-1]["coverage"] == "0.5"


def pure_baseline(directory, report, monkeypatch):
    meta = output.metadata(directory)
    meta["experiment"]["config"]["loop"]["max_attempts"] = 0
    output.publish(directory, "reports/experiment.json", json.dumps(meta))
    report.update(reason="evaluation_only", mode="frozen_evaluation", attempts=[], selected_version="root")
    report["evaluations"] = [dict(report["evaluations"][-1], snapshot_id="root")]
    monkeypatch.setattr(output, "read_report", lambda _: report)


def commit_task_failures(tmp_path, barrier=None, *, evaluation_id="frozen-test"):
    frozen = evaluation_id == "frozen-test"
    value = config(attempts=0 if frozen else 1)
    value["benchmark"] = dict(use="swebench", config=dict(source="swebench_lite_v1"))
    directory = prepared(tmp_path / "experiment", value, commit=False)
    snapshot = commit_preparation(directory, dict(train=24, val=12, test=35))
    run = directory / "run"
    store = SnapshotStore(run, FileRules(lambda _: True, "fixture"))
    archive = Archive(run, "unit", snapshots={"unit": store})
    journal = Journal(archive)
    if frozen:
        journal.put("run:mode", "frozen_evaluation")
    journal.put(
        "run:finished",
        dict(
            reason="evaluation_incomplete" if frozen else "attempt_limit",
            selected_version="unselected" if barrier == "wrong_snapshot" else snapshot,
            versions=[snapshot],
        ),
    )
    items = [
        dict(
            task_id=f"test-{index}",
            repetition=0,
            snapshot_id=snapshot,
            status="graded",
            calls=[],
            score_source="graded",
            scores=dict(resolved=int(index < 24)),
        )
        for index in range(35)
    ]
    items[-2].update(
        status="error",
        failed_stage="execute",
        failure_kind="execution_timeout",
        retries=0,
        calls=[dict(stage="execute", retryable=True, failure_facts=dict(task_failure_kind="execution_timeout"))],
        score_source="failure",
    )
    last_status = barrier if barrier in ("cancelled", "not_started") else "error"
    last_stage = "grade" if barrier == "grade_failure" else "execute"
    failure_facts = dict(output=dict(failure_kind="task_exit"))
    if barrier == "gateway_503":
        failure_facts = dict(http_status=503, output=dict(failure_kind="transient"))
    elif barrier == "unknown":
        failure_facts = {}
    items[-1].update(
        status=last_status,
        failed_stage=last_stage,
        calls=[dict(stage=last_stage, error="fixture failure", fatal=barrier == "facility", failure_facts=failure_facts)],
        score_source="failure",
    )
    report = dict(
        run_id="unit",
        evaluation_id=evaluation_id,
        snapshot_id=snapshot,
        attempt_id=None,
        split="test",
        conditions_id="frozen-conditions",
        complete=False,
        planned=35,
        valid=33,
        errors=1 + int(last_status == "error"),
        failure_scored=2,
        cancelled=int(last_status == "cancelled"),
        not_started=int(last_status == "not_started"),
        denominator=35,
        coverage=33 / 35,
        missing_policy="failure_score",
        metrics=dict(resolved=24 / 35),
        items=items,
        recovery=dict(max_retries=0),
        conditions=dict(
            grader="swebench:4.1.0",
            runtime="fixture",
            tasks=[[item["task_id"], item["task_id"]] for item in items],
            repetitions=1,
            grading_metering=dict(mode="none", no_model=True),
            primary_metric="resolved",
            metrics=dict(resolved=metric("Resolved", "Fraction of instances resolved", failure_score=0)),
            failure_scores=dict(resolved=0),
            require_all_graded=True,
            score_on_model_call_budget=True,
            score_on_execution_timeout=True,
        ),
    )
    validate_report(report)
    EvaluationRecorder(archive, invocation="manual" if frozen else None)(dict(kind="report", report=report))
    return directory


@pytest.mark.parametrize("evaluation_id", ["frozen-test", "test-audit"])
def test_test_execution_failures_show_score_with_original_denominator(tmp_path, evaluation_id):
    directory = commit_task_failures(tmp_path, evaluation_id=evaluation_id)
    before = (directory / "run/archive.jsonl").read_bytes()
    result = output.summarize(directory)

    assert not result["final_complete"]
    assert result["metrics"]["resolved"] == pytest.approx(24 / 35)
    entry = (directory / "README.md").read_text()
    score_label = "Test 成绩（执行失败题按失败计分）"
    assert f"{score_label}：24/35 · Resolved=68.57%" in entry
    assert "正常完成 33/35" in entry and "失败计分 2" in entry and "评分分母 35" in entry
    assert f"{score_label}：Resolved=68.57%" in console(result)
    rows = list(csv.DictReader(io.StringIO((directory / "reports/evaluations.csv").read_text())))
    assert rows[0]["complete"] == "False" and rows[0]["denominator"] == "35"
    assert float(rows[0]["resolved"]) == pytest.approx(24 / 35)
    public_report = json.loads((directory / "reports/report.json").read_text())
    assert public_report["reason"] == ("evaluation_incomplete" if evaluation_id == "frozen-test" else "attempt_limit")
    assert public_report["evaluations"][0]["complete"] is False
    index = output.batch_index(tmp_path)
    assert index["experiments"] == 1 and index["comparisons"] == []
    assert "Resolved=68.57%（执行失败题按失败计分）" in Path(index["readme"]).read_text()
    assert (directory / "run/archive.jsonl").read_bytes() == before


@pytest.mark.parametrize("barrier", ["cancelled", "not_started", "wrong_snapshot", "grade_failure", "facility", "gateway_503", "unknown"])
def test_incomplete_frozen_evaluation_with_unscored_work_hides_score(tmp_path, barrier):
    directory = commit_task_failures(tmp_path, barrier)
    result = output.summarize(directory)

    assert not result["final_complete"] and result["metrics"] is None
    assert "Resolved=68.57%" not in (directory / "README.md").read_text()
    assert "Resolved=68.57%" not in console(result)
    rows = list(csv.DictReader(io.StringIO((directory / "reports/evaluations.csv").read_text())))
    assert rows[0]["resolved"] == ""


def test_frozen_evaluation_publishes_resource_origin(directory, report, monkeypatch):
    pure_baseline(directory, report, monkeypatch)
    source = directory.parent / "source" / "run"
    source.mkdir(parents=True)
    (source.parent / "changes.md").write_text("# Source changes")
    meta = output.metadata(directory)
    meta["transfer"] = {"from": str(source), "resources": ["prompt"]}
    output.publish(directory, "reports/experiment.json", json.dumps(meta))
    output.publish(directory, "input/transfer-provenance.json", json.dumps(dict(selected_version="child")))

    result = output.summarize(directory)

    assert result["final_complete"]
    assert "[查看实际资源修改与来源](changes.md)" in (directory / "README.md").read_text()
    changes = (directory / "changes.md").read_text()
    assert str(source) in changes
    assert "[查看源版本实际修改](../source/changes.md)" in changes
    assert "[完整导入清单与来源凭据](input/transfer-provenance.json)" in changes
