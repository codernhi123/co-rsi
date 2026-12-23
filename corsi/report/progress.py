# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only progress observation and allowlisted failure diagnostics."""

import json
import re
import threading
from datetime import UTC, datetime
from pathlib import Path

from corsi.report.live import LiveRun
from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

STAGES = {"prepare": "数据准备", "init": "初始化", "run": "运行", "preflight": "依赖检查"}
ROLES = {
    "train": "训练试跑",
    "probe": "训练探针",
    "val": "验证",
    "test": "最终评测",
    "initial_validation": "初始验证",
    "parent_validation": "父本验证",
    "candidate_validation": "候选验证",
}
OPERATORS = {
    "select": "版本选择",
    "rollout": "训练采样",
    "diagnose": "问题诊断",
    "optimize": "资源修改",
    "filter": "资源检查",
    "gate": "准入",
}


def http_failure(value):
    text = str(value)
    worker = re.findall(r"\b(upstream model|local model gateway) HTTP ([45]\d{2})\b", text)
    if worker:
        labels = {"upstream model": "上游模型", "local model gateway": "本地模型网关"}
        return " · ".join(f"{labels.get(source)} HTTP {code}" for source, code in dict.fromkeys(worker))
    match = re.search(r"Model HTTP (\d{3})\b", text)
    if not match:
        return None
    code = match.group(1)
    label = "模型服务拒绝请求，请核对模型名及调用权限" if code in ("401", "403") else "模型服务请求失败"
    return f"{label}（HTTP {code}）"


def failure_reason(root, *, evaluation_ids=None, task_ids=None):
    """Only disclose allowlisted diagnostics, never provider bodies or task content."""
    root = Path(root)
    run = root if (root / "archive.jsonl").is_file() else root / "run"
    path = run / "logs/runtime.log"
    since = None
    try:
        command = json.loads((Path(root) / "logs/last-command.json").read_bytes())
        if command.get("at"):
            since = datetime.fromisoformat(command["at"]).timestamp()
    except (OSError, ValueError, TypeError, KeyError):
        pass
    try:
        if path.is_symlink():
            return None
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 512 * 1024))
            lines = stream.read().decode("utf-8", errors="replace").splitlines()
        seen = set()
        for line in reversed(lines):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("source") != "corsi":
                continue
            if since is not None:
                try:
                    if datetime.fromisoformat(event["time"]).timestamp() < since:
                        continue
                except (KeyError, ValueError, TypeError):
                    continue
            if event.get("event") not in ("evaluation_call_completed", "run_error"):
                continue
            if evaluation_ids is not None and event.get("evaluation_id") not in evaluation_ids:
                continue
            if task_ids is not None and event.get("task_id") not in task_ids:
                continue
            identity = (event.get("evaluation_id"), event.get("task_id"))
            if not event.get("error") and event.get("event") != "run_error":
                continue
            if identity in seen:
                continue
            seen.add(identity)
            reason = http_failure(event.get("error") or event.get("message", ""))
            if reason:
                return reason
    except (OSError, ValueError):
        pass
    return None


class Progress:
    def __init__(self, root, stage, console, sink=None, *, run_dir=None):
        self.stage = stage
        self.console, self.sink = console, sink
        self.view = LiveRun(run_dir if run_dir is not None else Path(root) / "run")
        self.stop_event = threading.Event()
        self.thread = None
        self.started = datetime.now(UTC)
        self.tty = bool(getattr(console, "isatty", lambda: False)())
        self.inline = None
        self.closed = False
        self.previous = {}
        self.notices = set()
        self.secrets = secrets_from()

    @staticmethod
    def _write(output, value):
        if output is None:
            return
        try:
            output.write(value)
            output.flush()
        except Exception:  # noqa: S110
            # Display failures cannot change the command result.
            pass

    def say(self, message, *, evaluation=None):
        if self.closed:
            return
        self._write(self.sink, message + "\n")
        self._write(self.console, message + "\n")

    def __enter__(self):
        self.say(f"[{STAGES.get(self.stage, self.stage)}] 开始")
        if self.stage in ("init", "run"):
            try:
                thread = threading.Thread(target=self.watch, daemon=True)
                thread.start()
                self.thread = thread
            except Exception:
                self.thread = None
        return self

    def __exit__(self, kind, value, traceback):
        self.stop_event.set()
        if self.thread:
            # The final poll can take longer than a normal tick while it reads
            # newly committed evaluation reports. Let it flush before closing.
            self.thread.join()
        elif self.stage == "run":
            self.poll()
        self.say(f"[{STAGES.get(self.stage, self.stage)}] " + ("失败，详见运行日志" if kind else "结束"))
        self.closed = True

    def watch(self):
        self.poll()
        while not self.stop_event.wait(0.1):
            self.poll()
        self.poll()

    def poll(self):
        try:
            formal, observed, evaluations = self.view.read()
            changes = []
            for events, render in ((formal, self._formal), (observed, self._observed)):
                for event in events:
                    if self._recent(event):
                        at = datetime.fromisoformat(event.get("observed_at") or event["occurred_at"])
                        changes.append((at.timestamp(), render, event))
            if self.stage == "run":
                for row in evaluations:
                    for at, message in self._evaluation_changes(row):
                        changes.append((at, self.say, (message, row["evaluation_id"])))
            for _, render, value in sorted(changes, key=lambda change: change[0]):
                if render == self.say:
                    message, identity = value
                    render(message, evaluation=identity)
                else:
                    render(value)
        except Exception:
            # A missing, partial or malformed view is retried at the next tick.
            return

    def _recent(self, event):
        try:
            at = datetime.fromisoformat(event.get("observed_at") or event["occurred_at"])
            return at >= self.started
        except (ValueError, KeyError, TypeError):
            return False

    def _text(self, value):
        if not isinstance(value, str):
            return ""
        redacted = redact_text(value, self.secrets)
        return "".join(char if char.isprintable() else " " for char in redacted[:500])

    def _context(self, event):
        fields = []
        attempt = self._text(event.get("attempt_id"))
        if attempt:
            fields.append(f"轮次 {attempt}")
        for key, label in (
            ("parent_snapshot_id", "父本"),
            ("candidate_snapshot_id", "候选"),
            ("snapshot_id", "版本"),
            ("selected_version", "选中版本"),
        ):
            version = self._text(event.get(key))
            if version:
                fields.append(f"{label} {version[:12]}")
        if event.get("split"):
            fields.append(f"划分 {self._text(event['split'])}")
        return " · ".join(fields)

    def _scores(self, metrics):
        return " · ".join(f"{self._text(name)}={value:.6g}" for name, value in metrics.items())

    def _decision_scores(self, event):
        fields = []
        for role, name in (("parent", "父本成绩"), ("candidate", "候选成绩")):
            scores = self._scores(event.get(role + "_metrics", {}))
            if scores:
                fields.append(f"{name} {scores}")
        return fields

    def _stage(self, stage, call, status, event):
        label = OPERATORS.get(stage)
        if not label:
            return
        key = (call, stage, status == "started")
        if key in self.notices:
            return
        self.notices.add(key)
        outcome = {
            "started": "开始",
            "accepted": "通过",
            "rejected": "未通过",
            "completed": "完成",
            "failed": "失败",
            "cancelled": "已取消",
            "timeout": "超时",
        }
        details = [self._context(event)]
        if status != "started":
            details.extend(self._decision_scores(event))
            reason = event.get("reason")
            if status in ("accepted", "rejected"):
                details.append(self._text(reason))
            elif status == "failed":
                details.append(http_failure(reason) or self._text(event.get("failure_kind")))
        self.say(" · ".join(filter(None, [f"[{label}] {outcome.get(status, '结束')}", *details])))

    def _formal(self, event):
        kind = event["kind"]
        metadata = event.get("metadata") or {}
        key = metadata.get("key", "")
        if kind == "runtime_recorded" and key.startswith("call:") and key.endswith(":identity"):
            self._stage(event.get("stage"), event.get("call_id"), "started", event)
        elif kind in ("stage_result", "call_result"):
            stage = event.get("stage") or metadata.get("stage")
            attempt = event.get("attempt_id")
            call = event.get("call_id") or metadata.get("step_id") or f"{attempt}:{stage}"
            self._stage(stage, call, event.get("status"), event)
        elif kind in ("attempt_started", "attempt_finished") or key == "run:finished":
            title = {
                "attempt_started": "[演进] 开始尝试",
                "attempt_finished": "[演进] 尝试结束",
            }.get(kind, "[运行] 编排结束")
            result = self._text(event.get("status"))
            reason = event.get("reason")
            if result == "failed":
                reason = http_failure(reason) or self._text(event.get("failure_kind"))
            else:
                reason = self._text(reason)
            fields = [title, self._context(event), result, *self._decision_scores(event), reason]
            self.say(" · ".join(filter(None, fields)))

    def _observed(self, event):
        kind = event.get("kind")
        if kind == "stage_started":
            self._stage(event.get("stage"), event.get("call_id"), "started", event)
        if kind in ("evaluation_reused", "run_result_reused") and kind not in self.notices:
            self.notices.add(kind)
            self.say("[恢复] 复用已有记录")
        if kind == "evaluation_call_completed" and event.get("error"):
            reason = http_failure(event["error"])
            if reason and reason not in self.notices:
                self.notices.add(reason)
                self.say("[调用异常] " + reason)

    def _evaluation_changes(self, row):
        identity = row["evaluation_id"]
        previous = self.previous.get(identity)
        counts = dict(evaluated_questions=0, valid_samples=0, failed_samples=0, cancelled=0, not_started=0)
        updates = row["updates"]
        offset = len(previous["updates"]) if previous else 0
        started = self.started.timestamp()
        if previous is None and row["reported"] and row["reported_at"] < started:
            self.previous[identity] = row
            return []
        self.previous[identity] = row
        role = ROLES.get(row["role"], "评测")
        context = self._context(row)

        def message(counts, scores="", *, reported=False):
            parts = [f"[{role}]", context]
            if counts["evaluated_questions"] is not None:
                parts.append(f"已评 {counts['evaluated_questions']}/{row['question_count']} 题")
            if row["repetitions"] > 1:
                parts.append(f"有效采样 {counts['valid_samples']}/{row['planned']}")
            if reported or counts["failed_samples"]:
                parts.append(f"失败 {counts['failed_samples']}")
            pending = counts["cancelled"] + counts["not_started"]
            if pending:
                parts.append(f"未完成 {pending}")
            if reported and counts.get("coverage") is not None:
                parts.append(f"覆盖率 {counts['coverage']:.2%}")
            if scores:
                parts.append(f"成绩 {scores}")
            return " · ".join(filter(None, parts))

        changes = []
        if previous is None:
            while offset < len(updates) and updates[offset][0] < started:
                counts = updates[offset][1]
                offset += 1
            changes.append((max(row["started_at"], started), message(counts)))
        for at, counts in updates[offset:]:
            changes.append((at, message(counts)))
        if row["reported"] and not (previous and previous["reported"]):
            scores = self._scores(row.get("metrics", {})) if row.get("complete") is not False else ""
            if scores and row.get("primary_binary"):
                solved, denominator = row["primary_binary"]
                scores = f"{solved}/{denominator} · {scores}"
            changes.append((row["reported_at"], message(row, scores, reported=True)))
        return changes


__all__ = ["OPERATORS", "Progress", "ROLES", "STAGES", "failure_reason", "http_failure"]
