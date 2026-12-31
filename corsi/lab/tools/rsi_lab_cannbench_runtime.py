# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run and project a CANNBench job inside its existing Linux runtime image."""

import json
import logging
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import rsi_lab_records as records

_RUN = Path("/work/runs/lab")
_PUBLIC = Path("/rsi-public")
_EVENTS = {
    "attempt_started",
    "attempt_finished",
    "stage_result",
    "evaluation_recorded",
    "snapshot_recorded",
    "version_promoted",
    "execution_started",
    "execution_finished",
}
_METRICS = {
    "score",
    "correct",
    "baseline_us",
    "candidate_us",
    "speedup",
    "speedup_ratio",
    "performance",
    "accuracy",
    "correct_rate",
}
_CALL_FIELDS = ("call_id", "stage", "role", "status", "attempt_id", "finished_at")
_EVENT_FIELDS = ("kind", "at", "occurred_at", "attempt_id", "call_id", "stage", "status")
_REASONS = {
    "attempt_limit",
    "budget_exhausted",
    "cancelled",
    "evaluation_only",
    "no_change",
    "timeout",
    "rejected_gate",
    "failed",
}


def _token(value):
    return value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9._:+/-]{1,150}", value) else None


def _fields(row, fields):
    return {key: _token(row.get(key)) for key in fields}


def _progress(row):
    if not isinstance(row, dict):
        return None
    count_keys = (
        "planned",
        "completed",
        "repetitions",
        "question_count",
        "evaluated_questions",
        "valid_samples",
        "failed_samples",
    )
    counts = {}
    for key in count_keys:
        value = row.get(key)
        if type(value) is int and value >= 0:
            counts[key] = value
    return dict(
        _fields(row, ("evaluation_id", "attempt_id", "split", "role", "snapshot_id")),
        reported=row.get("reported") is True,
        **counts,
    )


def _evaluation(row):
    metrics = {
        key: value
        for key, value in row["metrics"].items()
        if key in _METRICS and type(value) in (int, float) and math.isfinite(value)
    }
    snapshot = row.get("snapshot_id")
    snapshot_id = snapshot if isinstance(snapshot, str) and re.fullmatch(r"[0-9a-f]{64}", snapshot) else None
    return dict(
        _fields(row, ("evaluation_id", "split", "at", "attempt_id", "call_id")),
        snapshot_id=snapshot_id,
        metrics=metrics,
        complete=row.get("complete") is True,
        is_probe=row.get("is_probe") is True,
        **({"progress": _progress(row["progress"])} if row.get("progress") else {}),
    )


def _result(value):
    if not isinstance(value, dict):
        return None
    return dict(_fields(value, ("status", "selected_version")), reason=_reason(value))


def _reason(row):
    reason = row.get("reason")
    return reason if isinstance(reason, str) and reason in _REASONS else None


def projection(run_dir, child_exited):
    state = records.summary(run_dir) if (run_dir / "archive.jsonl").is_file() else {}
    result = _result(state.get("result"))
    calls = [_fields(row, _CALL_FIELDS) for row in state.get("calls", [])]
    evaluations = [_evaluation(row) for row in state.get("evaluations", [])]
    attempts = {}
    order = []
    for ident in state.get("attempt_order", []):
        key = _token(ident)
        if key:
            row = state["attempts"][ident]
            stages = {stage: _token(status) for stage, status in row.get("stages", {}).items() if _token(stage)}
            attempts[key] = dict(
                _fields(row, ("attempt_id", "started_at", "finished_at", "status")), stages=stages, reason=_reason(row)
            )
            order.append(key)
    events = [_fields(row, _EVENT_FIELDS) for row in state.get("events", []) if row.get("kind") in _EVENTS]
    usage = state.get("usage") or {}
    usage_fields = (
        "known_tokens",
        "known_token_records",
        "reported_tokens",
        "calls",
        "reported_complete",
        "complete",
        "incomplete_usage",
        "unknown_call_counts",
        "unmetered",
    )
    public_usage = {key: usage[key] for key in usage_fields if isinstance(usage.get(key), (int, bool))}
    return dict(
        optimization_flow=state.get("optimization_flow"),
        run_id=_token(state.get("run_id")),
        result=result,
        resumable=bool(state.get("config_recorded") and not result),
        child_exited=child_exited,
        attempts=attempts,
        attempt_order=order,
        calls=calls,
        evaluations=evaluations,
        evaluation_progress=[_progress(row) for row in state.get("evaluation_progress", [])],
        versions=[_fields(row, ("snapshot_id", "at")) for row in state.get("versions", [])],
        promoted=[_token(item) for item in state.get("promoted", [])],
        events=events,
        usage=public_usage,
    )


def _publish(child_exited=False):
    value = projection(_RUN, child_exited)
    target = _PUBLIC / "state.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=_PUBLIC, delete=False) as stream:
        path = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, allow_nan=False)
            stream.close()
            path.chmod(0o644)
            path.replace(target)
        finally:
            path.unlink(missing_ok=True)


def run_command(mode, rounds, settings, operators_config=False):
    command = ["/usr/local/bin/corsi-product", mode, "--run-dir", str(_RUN)]
    if mode == "run":
        command += [
            "--project",
            "/inputs/initial.tar.gz",
            "--dataset-root",
            "/opt/private-bench",
            "--operator",
            settings.get("operator", "level1/exp"),
            "--grading-config",
            "/inputs/grading.yaml",
            "--max-attempts",
            rounds,
        ]
        if settings.get("optimization_flow") == "tree_exploration":
            command += [
                "--optimization-flow",
                "tree_exploration",
                "--exploration-workers",
                str(settings.get("exploration_workers", 4)),
                "--evaluation-workers",
                str(settings.get("evaluation_workers", 4)),
            ]
        if operators_config:
            command += ["--operators-config", "/inputs/operators.json"]
    return command


def run(mode, rounds):
    settings_path = Path("/inputs/runtime-settings.json")
    settings = json.loads(settings_path.read_text()) if settings_path.is_file() else {}
    command = run_command(mode, rounds, settings, Path("/inputs/operators.json").is_file())
    os.umask(0o077)
    _RUN.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    interrupted = False
    with (_RUN.parent / "gateway-private.log").open("ab") as log:
        child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT)

        def forward(signum, frame):
            nonlocal interrupted
            interrupted = True
            if child.poll() is None:
                child.send_signal(signum)

        signal.signal(signal.SIGTERM, forward)
        signal.signal(signal.SIGINT, forward)
        try:
            while child.poll() is None:
                _publish()
                time.sleep(1.5)
        finally:
            if child.poll() is None:
                child.terminate()
            code = child.wait()
            _publish(child_exited=not interrupted and code == 0)
    if code:
        logger = logging.Logger(__name__)
        logger.addHandler(logging.StreamHandler(sys.stdout))
        logger.error("CANNBench 运行结束，退出码 %s。公开阶段及评分见实验详情。", code)
    return code if code >= 0 else 128 - code


def export(snapshot, filename):
    if not re.fullmatch("[a-f0-9]{64}", snapshot) or not re.fullmatch(r"[a-zA-Z0-9_.-]+\.zip", filename):
        raise ValueError("Invalid export request")
    try:
        from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
    except ImportError as exc:
        raise RuntimeError("导出快照需要安装 corsi 运行时。") from exc

    exports = _PUBLIC / "exports"
    exports.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=exports) as temp:
        temp = Path(temp)
        project = temp / "source"
        store = SnapshotStore(_RUN, FileRules(lambda _: True, "product"), create=False)
        with store.materialize(store.load(snapshot)) as workspace:
            shutil.copytree(Path(workspace) / "project", project)
        archive = Path(shutil.make_archive(str(temp / "source"), "zip", project))
        archive.chmod(0o644)
        archive.replace(exports / filename)


def _main():
    action, *args = sys.argv[1:]
    if action == "run" and len(args) == 2:
        mode, rounds = args
        if mode in ("run", "resume") and rounds.isdigit():
            return run(mode, rounds)
    if action == "export" and len(args) == 2:
        export(*args)
        return 0
    if action == "project" and not args:
        _publish()
        return 0
    return "Invalid CANNBench action"


if __name__ == "__main__":
    raise SystemExit(_main())
