# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Human diagnostics remain optional and cannot become execution decisions."""

import io
import json
import os

from corsi.report.progress import Progress, failure_reason
from corsi.substrate.telemetry.command_logging import _Log


def plan(root, repetitions=1):
    import hashlib
    from datetime import UTC, datetime

    run = root / "run"
    identity = ("run-id", "final")
    token = hashlib.sha256(repr(identity).encode()).hexdigest()
    folder = run / "evaluations" / token
    folder.mkdir(parents=True)
    event = dict(run_id=identity[0], record_id="first", kind="attempt_started")
    (run / "archive.jsonl").write_text(json.dumps(dict(sequence=1, event=event)) + "\n")
    (folder / "0.json").write_text(
        json.dumps(
            dict(
                kind="plan",
                run_id=identity[0],
                evaluation_id=identity[1],
                split="test",
                started_at=datetime.now(UTC).timestamp(),
                conditions=dict(tasks=[["PRIVATE_TASK_1"], ["PRIVATE_TASK_2"]], repetitions=repetitions),
            )
        )
    )
    return folder


def item(folder, sequence, task, repetition=0, status="graded"):
    (folder / f"{sequence}.json").write_text(
        json.dumps(
            dict(
                kind="item",
                run_id="run-id",
                evaluation_id="final",
                item=dict(task_id=task, repetition=repetition, status=status, output="PRIVATE_ANSWER"),
            )
        )
    )


def test_progress_uses_durable_counts_without_exposing_tasks(tmp_path):
    console, log = io.StringIO(), io.StringIO()
    progress = Progress(tmp_path, "run", console, log)
    folder = plan(tmp_path)
    progress.poll()
    item(folder, 1, "PRIVATE_TASK_1")
    progress.poll()
    stamp = folder.stat()
    item(folder, 2, "PRIVATE_TASK_2", status="error")
    # Consecutive appends can share a directory timestamp on CI filesystems.
    os.utime(folder, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    progress.poll()
    progress.poll()
    text = console.getvalue()
    assert "已评 0/2 题" in text and "已评 1/2 题" in text
    assert "已评 1/2 题 · 失败 1" in text
    assert "PRIVATE" not in text and text == log.getvalue()


def test_only_allowlisted_failure_reason_is_disclosed(tmp_path):
    path = tmp_path / "run/logs/runtime.log"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            dict(
                source="corsi",
                event="evaluation_call_completed",
                error="AdapterError: TrustedModelGateway: Model HTTP 403 PRIVATE_PROVIDER_BODY sk-secret",
            )
        )
        + "\n"
    )
    reason = failure_reason(tmp_path)
    assert "HTTP 403" in reason and "调用权限" in reason
    assert "PRIVATE" not in reason and "sk-secret" not in reason
    path.write_text("untrusted Model HTTP 401\n")
    assert failure_reason(tmp_path) is None


def test_progress_sink_failure_never_stops_work(tmp_path, monkeypatch):
    class Broken:
        @staticmethod
        def write(_):
            raise OSError("broken diagnostic sink")

        @staticmethod
        def flush():
            raise OSError("broken diagnostic sink")

    def unavailable(_):
        raise RuntimeError("cannot create diagnostic thread")

    monkeypatch.setattr("threading.Thread.start", unavailable)
    done = []
    with Progress(tmp_path, "run", Broken(), Broken()):
        done.append(True)
    assert done == [True]


def test_slow_final_poll_keeps_the_committed_score_before_exit(tmp_path, monkeypatch):
    import time
    from threading import Event

    output = io.StringIO()
    progress = Progress(tmp_path, "run", output)
    entered = Event()
    started_at = progress.started.timestamp()
    row = dict(
        evaluation_id="test-audit",
        split="test",
        role="test",
        reported=True,
        started_at=started_at,
        reported_at=started_at + 1,
        updates=[],
        question_count=24,
        evaluated_questions=24,
        repetitions=1,
        failed_samples=0,
        cancelled=0,
        not_started=0,
        coverage=1.0,
        metrics={"resolved": 19 / 24},
        primary_binary=(19, 24),
    )

    def read():
        if not entered.is_set():
            entered.set()
            time.sleep(1.05)
        return [], [], [row]

    monkeypatch.setattr(progress.view, "read", read)
    with progress:
        assert entered.wait(1)
    lines = output.getvalue().splitlines()
    assert lines[-1] == "[运行] 结束"
    scores = [line for line in lines[:-1] if "成绩" in line]
    assert len(scores) == 1
    assert "成绩 19/24" in scores[0] and "覆盖率 100.00%" in scores[0] and "失败 0" in scores[0]


def test_overview_update_uses_recorded_test_time_without_regressing_for_old_events(tmp_path):
    from corsi.report.records import overview

    initial = dict(kind="attempt_started", run_id="run", record_id="init", occurred_at="2026-12-09T07:20:00+00:00")
    test = dict(
        kind="evaluation_recorded",
        run_id="run",
        record_id="test",
        occurred_at="2026-12-09T06:17:12+00:00",
        evaluation_id="test-audit",
        purpose="test",
        snapshot={"snapshot_id": "source"},
        metrics={"resolved": 19 / 24},
    )
    path = tmp_path / "archive.jsonl"

    def write(last):
        path.write_text("".join(json.dumps(dict(sequence=i, event=e)) + "\n" for i, e in enumerate((initial, last), 1)))

    write(dict(test, observed_at="2026-12-09T07:40:52+00:00"))
    assert overview(tmp_path)["updated_at"] == "2026-12-09T07:40:52+00:00"
    write(test)
    assert overview(tmp_path)["updated_at"] == initial["occurred_at"]


def test_progress_does_not_split_streaming_secret_redaction(monkeypatch):
    monkeypatch.setenv("DIAGNOSTIC_API_KEY", "abcdef-test-secret")
    stream = io.StringIO()
    log = _Log(stream)
    log.write("abc")
    log.progress("[运行] 评分进度 1/2\n")
    log.write("def-test-secret")
    log.finish()
    assert "abcdef-test-secret" not in stream.getvalue()
    assert "abc" not in stream.getvalue()


def test_committed_report_recovers_counts_when_a_mirrored_item_is_missing(tmp_path):
    import hashlib

    from corsi.report.records import evaluation_progress

    folder = plan(tmp_path)
    item(folder, 1, "PRIVATE_TASK_1")
    report = json.loads((folder / "0.json").read_bytes())
    report.update(planned=2, valid=2, errors=0, cancelled=0, not_started=0)
    final = folder / "3.json"
    data = json.dumps(dict(kind="report", report=report)).encode()
    final.write_bytes(data)
    run = tmp_path / "run"
    reference = dict(path=str(final.relative_to(run)), sha256=hashlib.sha256(data).hexdigest())
    active = evaluation_progress(run)
    finished = evaluation_progress(run, references={"final": [reference]})
    assert (active[0]["completed"], active[0]["reported"]) == (1, False)
    assert (finished[0]["completed"], finished[0]["reported"]) == (2, True)
    final.write_bytes(data + b" ")
    unverifiable = evaluation_progress(run, references={"final": [reference]})
    assert (unverifiable[0]["completed"], unverifiable[0]["reported"]) == (1, False)


def test_evaluation_role_uses_reserved_kernel_identity():
    from corsi.report.records import evaluation_role

    assert evaluation_role("val", "baseline", None) == "initial_validation"
    assert evaluation_role("val", "attempt-2-group:baseline", None) == "parent_validation"
    assert evaluation_role("val", "attempt-2:candidate-val", "attempt-2") == "candidate_validation"
    assert evaluation_role("val", "user:candidate-val", None) == "val"
    assert evaluation_role("val", "user:baseline", None) == "val"


def test_stage_view_preserves_formal_verdict_over_artifact(tmp_path):
    import hashlib

    from corsi.report.records import RunContext

    data = json.dumps(dict(value=dict(accepted=False, reason="old artifact"))).encode()
    (tmp_path / "gate.json").write_bytes(data)
    reference = dict(path="gate.json", sha256=hashlib.sha256(data).hexdigest())
    view = RunContext(tmp_path)
    event = dict(
        kind="stage_result",
        stage="gate",
        attempt_id="attempt-0",
        status="accepted",
        reason="committed verdict",
        artifacts=[reference],
    )
    assert view.project(event)["status"] == "accepted"
    assert view.project(event)["reason"] == "committed verdict"
    legacy = view.project(dict(event, status="completed", reason=None))
    assert (legacy["status"], legacy["reason"]) == ("rejected", "old artifact")


def test_failed_stage_and_attempt_keep_raw_diagnostics_off_terminal(tmp_path):
    output = io.StringIO()
    progress = Progress(tmp_path, "run", output)
    fields = dict(attempt_id="attempt-1", status="failed", failure_kind="operator", reason="private provider output")
    progress._formal(dict(kind="stage_result", stage="gate", **fields))
    progress._formal(dict(kind="attempt_finished", **fields))
    assert "private provider output" not in output.getvalue()
    assert "[准入] 失败" in output.getvalue() and "[演进] 尝试结束" in output.getvalue()
