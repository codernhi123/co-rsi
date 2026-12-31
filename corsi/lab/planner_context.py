# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Bounded views of the current experiment for the Lab assistant."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal, get_args

from corsi.substrate.telemetry.log_redaction import redact_text, secrets_from

_LOG_ERROR = re.compile(r"(?i)\b(?:[\w.]*error|[\w.]*exception|fatal|failed|timeout|denied)\b")


RunSection = Literal[
    "status", "metrics", "logs", "config", "attempts", "evaluations", "batches", "versions", "calls", "events"
]
_PAGE_SIZE = 10
_STAGES = ("select", "rollout", "diagnose", "optimize", "filter", "gate")
_BATCH_FIELDS = (
    "role",
    "split",
    "question_count",
    "evaluated_questions",
    "failed_samples",
    "valid_samples",
    "complete",
    "coverage",
    "is_probe",
    "is_showcase",
    "reported",
)
_HISTORY_FIELDS = {
    "attempts": (
        "attempt_id",
        "round_number",
        "evolution_round",
        "status",
        "reason",
        "control",
        "started_at",
        "finished_at",
        "parent_snapshot_id",
        "snapshot_id",
    ),
    "evaluations": (
        "evaluation_id",
        "attempt_id",
        "snapshot_id",
        "call_id",
        "split",
        "complete",
        "coverage",
        "is_probe",
        "is_showcase",
        "at",
    ),
    "batches": (*_BATCH_FIELDS, "evaluation_id", "attempt_id", "snapshot_id", "started_at", "repetitions"),
    "versions": ("snapshot_id", "parent_snapshot_id", "attempt_id", "at"),
    "calls": ("call_id", "attempt_id", "stage", "status", "reason", "started_at", "finished_at"),
    "events": (
        "at",
        "kind",
        "level",
        "stage",
        "status",
        "reason",
        "attempt_id",
        "call_id",
        "evaluation_id",
        "split",
        "operation",
        "tool_kind",
    ),
}


def validate_query(section: str, offset: int) -> None:
    if section not in get_args(RunSection) or type(offset) is not int or offset < 0:
        raise ValueError("无效的实验查询")
    if offset and section not in _HISTORY_FIELDS:
        raise ValueError("该实验查询不支持分页")


def bound_run_facts(assistant, core, root, thread, revision, section, offset):
    """Verify the conversation both before and after reading archive files."""
    name = assistant.bound_run(core, root, thread, revision)
    try:
        detail = core.describe_run(root, name, read_only=True)
        facts = run_facts(detail, section, offset)
    except Exception:
        raise ValueError("暂时无法查询当前实验，请刷新进度。") from None
    if assistant.bound_run(core, root, thread, revision) != name:
        raise ValueError("实验关联已变化，请刷新进度。")
    return facts


def run_facts(detail: dict, section: str, offset: int = 0) -> dict:
    """Project selected fields only. Never forward complete jobs, calls or log files."""
    if section != "summary" or offset:
        validate_query(section, offset)
    secrets = secrets_from()

    def clean(value):
        text = redact_text(value, secrets)
        text = re.sub(r"(?i)\b(?:sk-[\w-]{8,}|Bearer\s+[\w.\-]+)", "[REDACTED]", text)
        return re.sub(r"https?://\S+", "[URL]", text)[:480]

    def fields(row, keys):
        result = {}
        if isinstance(row, dict):
            for key in keys:
                value = row.get(key)
                if isinstance(value, str):
                    result[key] = clean(value)
                elif isinstance(value, (bool, int, float)):
                    result[key] = value
        return result

    def numbers(row):
        if not isinstance(row, dict):
            return {}
        return {clean(k): v for k, v in list(row.items())[:32] if type(v) in (int, float)}

    facts = fields(detail, ("status", "resume_available", "stop_requested"))
    # Each evaluation row describes a batch, possibly sampled repeatedly.
    # Only the run configuration carries the size of each dataset split.
    counts = (detail.get("config") or {}).get("counts")
    splits = ("train", "val", "test")
    sizes = {}
    if isinstance(counts, dict):
        sizes = {k: counts[k] for k in splits if type(counts.get(k)) is int and counts[k] >= 0}
    facts["dataset"] = {"split_counts": sizes}
    if len(sizes) == len(splits) and len(counts) == len(sizes):
        facts["dataset"]["total_questions"] = sum(sizes.values())
    if section == "config":
        config = detail.get("config") or {}
        facts["config"] = fields(
            config,
            (
                "scenario",
                "primary_metric",
                "scoring",
                "method",
                "mutator",
                "max_attempts",
                "token_limit",
                "backend",
                "target",
                "worker",
                "round_limit",
                "scope",
            ),
        )
        facts["config"]["operators"] = fields(config.get("operators"), _STAGES)
        facts["config"]["orchestrator"] = fields(
            config.get("orchestrator_config"),
            (
                "num_epochs",
                "max_metric_calls",
                "reflection_minibatch_size",
                "skip_perfect_score",
                "acceptance_criterion",
                "candidate_selection_strategy",
                "use_merge",
            ),
        )
    if section in _HISTORY_FIELDS:
        source = "evaluation_progress" if section == "batches" else section
        rows = detail.get(source) or []
        end = offset + _PAGE_SIZE
        facts["page"] = dict(offset=offset, total=len(rows), next_offset=end if end < len(rows) else None)
        facts[section] = []
        if section == "versions":
            facts.update(fields(detail, ("selected_version",)))
        for row in rows[offset:end]:
            if not isinstance(row, dict):
                continue
            entry = fields(row, _HISTORY_FIELDS[section])
            if section in ("evaluations", "batches"):
                entry["metrics"] = numbers(row.get("metrics"))
            if section == "attempts":
                entry["stages"] = fields(row.get("stages"), _STAGES)
            facts[section].append(entry)
    if section in ("summary", "status", "metrics"):
        progress = detail.get("evaluation_progress") or []
        facts["evaluation_batches"] = len(progress)
        facts["evaluation_progress_truncated"] = len(progress) > 6
        facts["evaluation_progress"] = [fields(row, _BATCH_FIELDS) for row in progress[-6:] if isinstance(row, dict)]
    if section in ("summary", "status"):
        facts.update(fields(detail, ("optimization_flow",)))
        facts["recent_activity"] = [
            fields(row, ("at", "kind", "stage", "tool_kind")) for row in (detail.get("events") or [])[-3:]
        ]
        facts["phase"] = fields(detail.get("phase"), ("label", "attempts_started", "max_attempts", "round_summary"))
        facts["attempt_count"] = len(detail.get("attempts") or [])
        metric = (detail.get("config") or {}).get("primary_metric")
        scores = [
            (row.get("metrics") or {}).get(metric)
            for row in detail.get("evaluations") or []
            if row.get("split") == "val" and row.get("complete") and not row.get("is_probe")
        ]
        valid = [value for value in scores if type(value) in (int, float)]
        if valid:
            facts["best_validation"] = {clean(metric): max(valid)}
    if section in ("summary", "status", "logs"):
        facts["recovery"] = fields(detail.get("recovery"), ("message", "code"))
    if section in ("summary", "metrics"):
        usage = detail.get("usage") or {}
        facts["usage"] = numbers(usage)
        if isinstance(usage, dict):
            facts["usage"].update(fields(usage.get("summary"), ("tokens", "complete")))
        metrics = detail.get("metrics") or {}
        facts["metrics"] = {split: numbers(metrics.get(split)) for split in ("latest", "val", "test")}
    if section == "metrics":
        facts["evaluations"] = [
            {**fields(row, ("split", "complete", "is_probe", "at")), "metrics": numbers(row.get("metrics"))}
            for row in (detail.get("evaluations") or [])[-6:]
            if isinstance(row, dict)
        ]
    if section in ("summary", "logs"):
        facts["report"] = fields(detail.get("report"), ("status", "reason", "mode"))
        error = detail.get("status_detail") or detail.get("error")
        if isinstance(error, str):
            facts["error"] = clean(error)
    if section == "logs":
        facts["events"] = [
            fields(row, ("kind", "level", "at", "message", "event", "reason"))
            for row in (detail.get("events") or [])[-8:]
        ]
        facts["calls"] = [fields(row, ("stage", "status", "reason")) for row in (detail.get("calls") or [])[-6:]]
        facts["diagnostics"] = _diagnostics(detail, clean)
    return facts


def _diagnostics(detail, clean):
    if not detail.get("run_root"):
        return []
    root = Path(detail["run_root"]).resolve()
    entries = []
    for row in detail.get("logs") or []:
        if row.get("name") not in ("lab-prepare.log", "lab-init.log", "lab-run.log", "runtime.log"):
            continue
        path = Path(row["path"])
        if not path.resolve().is_relative_to(root) or path.is_symlink() or not path.is_file():
            continue
        try:
            with path.open("rb") as stream:
                stream.seek(max(0, path.stat().st_size - 16384))
                lines = stream.read(16384).decode("utf-8", "replace").splitlines()
        except OSError:
            continue
        for line in lines[-80:]:
            if len(line) <= 1000 and not line.lstrip().startswith("{") and _LOG_ERROR.search(line):
                entries.append({"source": row["name"], "message": clean(line)})
    return entries[-5:]
