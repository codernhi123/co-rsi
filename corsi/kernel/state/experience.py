# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Terminal-round evidence projection and recoverable experience persistence."""

import dataclasses
import difflib
import hashlib
import json

from corsi.contracts.interfaces import InvalidInsightError
from corsi.contracts.models import ExperienceInput, ExperienceSummary, Insight, OperatorContext
from corsi.kernel.dispatch.worker import decode
from corsi.kernel.dispatch.worker_model import collect_usage
from corsi.kernel.evaluation.evaluation_records import EvaluationRecorder
from corsi.substrate.metering.llm_meter import BudgetExhausted, CallContext, UsageRecorder
from corsi.substrate.storage._archive_storage import durable_publish
from corsi.substrate.storage.experience import fact_summary, render_history

_INSIGHT_MAX_CHARS = 500
_PATTERN_STATUSES = frozenset({"promoted", "admitted", "updated"})
_PITFALL_STATUSES = frozenset({"rejected_gate", "rejected_filter", "failed", "no_change"})


def _insight_kind(status: str) -> str:
    if status in _PATTERN_STATUSES:
        return "pattern"
    if status in _PITFALL_STATUSES:
        return "pitfall"
    return "hypothesis"


def _truncate_insight(text: str) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= _INSIGHT_MAX_CHARS:
        return collapsed
    return collapsed[: _INSIGHT_MAX_CHARS - 3].rstrip() + "..."


def _factual_insight_summary(row: dict) -> str:
    attempt_id = str(row.get("attempt_id") or "")
    status = str(row.get("status") or "")
    base = f"{attempt_id} ({status})"
    segments = []
    for ev in row.get("evaluations") or ():
        if not isinstance(ev, dict) or ev.get("split") != "train":
            continue
        metrics = ev.get("metrics")
        if not isinstance(metrics, dict) or not metrics:
            continue
        segments.append(", ".join(f"{k}={v}" for k, v in metrics.items()))
    if not segments:
        return _truncate_insight(base)
    return _truncate_insight(f"{base}: train {'; '.join(segments)}")


def _operator_evidence(evidence: ExperienceInput) -> ExperienceInput:
    train_only = tuple(ev for ev in evidence.evaluations if isinstance(ev, dict) and ev.get("split") == "train")
    return dataclasses.replace(evidence, evaluations=train_only)


def _insight_summary(row: dict) -> tuple[str, bool]:
    attempt_id = str(row.get("attempt_id") or "")
    status = str(row.get("status") or "")
    raw = str(row.get("summary") or "").strip()
    if row.get("summary_source") != "operator" or not raw or raw.startswith(f"{attempt_id}: {status}."):
        return _factual_insight_summary(row), True
    return _truncate_insight(f"{attempt_id} ({status}): {raw}"), False


def _bridge_insight(kernel, row: dict) -> None:
    run_state = getattr(kernel, "run_state", None)
    if run_state is None or not hasattr(run_state, "append_insights") or not hasattr(run_state, "has_record"):
        return
    attempt_id = str(row.get("attempt_id") or "")
    if not attempt_id:
        return
    call_key = f"experience:{attempt_id}"
    if kernel.journal.get(f"runstate:insights:{call_key}") is not None:
        return
    evidence_ids = tuple(
        sid
        for sid in dict.fromkeys((row.get("candidate_id"), row.get("parent_id")))
        if isinstance(sid, str) and sid and run_state.has_record(sid)
    )
    if not evidence_ids:
        return
    kind = _insight_kind(str(row.get("status") or ""))
    summary, is_factual = _insight_summary(row)
    insight = Insight(kind=kind, scope_globs=("*",), summary=summary, evidence_ids=evidence_ids)
    try:
        run_state.append_insights(call_key, (insight,), writer_allowed=True)
    except InvalidInsightError:
        if is_factual:
            raise
        fallback = Insight(
            kind=kind,
            scope_globs=("*",),
            summary=_factual_insight_summary(row),
            evidence_ids=evidence_ids,
        )
        run_state.append_insights(call_key, (fallback,), writer_allowed=True)


def history(kernel):
    return tuple(row["event"]["experience"] for row in kernel.archive.query(kind="experience_recorded"))


def project(kernel):
    records = history(kernel)
    directory = kernel.archive.directory / "experience"
    directory.mkdir(exist_ok=True)
    for name, content in (
        ("history.jsonl", "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records)),
        ("HISTORY.md", render_history(records)),
    ):
        durable_publish(directory / name, content.encode(), replace=True)


def evidence_for(kernel, event, *, parent_val_evaluation=None):
    parent = event.get("parent", {}).get("snapshot_id")
    child = event.get("candidate", {}).get("snapshot_id")
    changes = []
    if parent and child:
        before = kernel.snapshots.view(kernel.snapshots.load(parent), kernel.scope).files
        after = kernel.snapshots.view(kernel.snapshots.load(child), kernel.scope).files
        remaining = 24000
        for name in sorted(before.keys() | after.keys()):
            a, b = before.get(name, b""), after.get(name, b"")
            # ScopeView maps to FileState, not raw bytes.
            a, b = getattr(a, "content", a), getattr(b, "content", b)
            if a == b:
                continue
            diff = "".join(
                difflib.unified_diff(
                    a.decode("utf-8", "replace").splitlines(True),
                    b.decode("utf-8", "replace").splitlines(True),
                    fromfile=name,
                    tofile=name,
                )
            )
            text = diff[: min(6000, remaining)]
            remaining -= len(text)
            changes.append(
                dict(
                    path=name,
                    diff=text,
                    truncated=len(text) < len(diff),
                    before_sha256=hashlib.sha256(a).hexdigest(),
                    after_sha256=hashlib.sha256(b).hexdigest(),
                )
            )
    if parent_val_evaluation is None:
        reference = kernel.journal.get(f"{event['attempt_id']}:parent-val-reference")
        if reference:
            parent_val_evaluation = reference["evaluation_id"]
    evaluations = []
    # Never copy conditions, grading logs, private diagnostics, answers or Test.
    for suffix in ("train", "parent-val", "candidate-val"):
        evaluation_id = f"{event['attempt_id']}:{suffix}"
        if suffix == "parent-val" and parent_val_evaluation is not None and parent is not None:
            evaluation_id = parent_val_evaluation
        facts = EvaluationRecorder(kernel.archive).load(evaluation_id)
        if suffix == "parent-val" and evaluation_id == parent_val_evaluation:
            mismatch = "Experience parent Validation does not match the frozen parent"
            if not facts or facts[-1].get("kind") != "report":
                raise ValueError(mismatch)
            report = facts[-1]["report"]
            if report.get("split") != "val" or report.get("snapshot_id") != parent:
                raise ValueError(mismatch)
        if not facts and suffix == "train":
            reused = kernel.journal.get(f"{event['attempt_id']}:rollout-reference")
            if reused:
                facts = EvaluationRecorder(kernel.archive).load(reused["evaluation_id"])
        if facts:
            report = facts[-1]["report"]
            visible = {k: report[k] for k in ("evaluation_id", "split", "metrics", "complete", "coverage")}
            visible["conditions_id"] = hashlib.sha256(
                json.dumps(report["conditions"], sort_keys=True).encode()
            ).hexdigest()
            evaluations.append(visible)
    tasks = tuple(
        dict(task_id=t.task_id, content_id=t.content_id, public_input=t.public_input)
        for t in kernel.tasks
        if t.split == "train"
    )
    return ExperienceInput(
        kernel.archive.run_id,
        event["attempt_id"],
        tasks,
        parent,
        child,
        event["status"],
        tuple(changes),
        tuple(evaluations),
    )


def record_terminal(kernel, event, *, parent_val_evaluation=None, respect_run_stop=False):
    if kernel.experience is None:
        return
    key = f"{event['attempt_id']}:experience"
    existing = kernel.archive.get(key)
    if existing is not None:
        saved = existing.get("event", {}).get("experience")
        if isinstance(saved, dict):
            _bridge_insight(kernel, saved)
        return
    kernel.checkpoint("experience:before")
    evidence = evidence_for(kernel, event, parent_val_evaluation=parent_val_evaluation)
    operator_evidence = _operator_evidence(evidence)
    source, failure = "operator", None
    summary = None
    execution_id = f"{event['attempt_id']}:experience:0"
    spec = kernel.experience["operator"]
    try:
        result = kernel.executor.recover(execution_id)
        if result is None:
            if respect_run_stop and kernel.stop_reason():
                raise BudgetExhausted("Run stopped before experience execution")
            model = None
            if kernel.experience.get("model"):
                kernel.meter.check_budget()
                model = dict(
                    model=kernel.experience["model"],
                    meter=kernel.config["budget"],
                    facts=UsageRecorder(kernel.archive).facts(),
                    context=dict(
                        run_id=kernel.archive.run_id,
                        purpose="experience",
                        stage="experience",
                        attempt_id=event["attempt_id"],
                        snapshot_id=evidence.candidate_id or evidence.parent_id,
                        scope_id=execution_id,
                    ),
                )
            stop_options = dict(deadline=kernel.deadline, cancelled=kernel.cancelled) if respect_run_stop else {}
            result = kernel.executor.execute(
                execution_id,
                spec,
                "summarize",
                [operator_evidence, OperatorContext(call_id=execution_id)],
                timeout=kernel.experience["timeout"],
                model=model,
                **stop_options,
            )
        collect_usage(kernel.executor, kernel.archive, kernel.meter)
        if result["status"] != "completed":
            if kernel.experience.get("model") and not any(
                f.get("scope_id") == execution_id for f in UsageRecorder(kernel.archive).facts()
            ):
                model_config = kernel.experience["model"]
                kernel.meter.record(
                    execution_id + ":unknown",
                    CallContext(
                        run_id=kernel.archive.run_id,
                        purpose="experience",
                        stage="experience",
                        attempt_id=event["attempt_id"],
                        snapshot_id=evidence.candidate_id or evidence.parent_id,
                        scope_id=execution_id,
                    ),
                    None,
                    provider=model_config["provider"],
                    model=model_config["model_name"],
                    complete=False,
                    automatic=True,
                    granularity="aggregate",
                    call_count=None,
                    scope_id=execution_id,
                )
            raise ValueError("experience_execution_failed")
        summary = decode(result["value"])
        if not isinstance(summary, ExperienceSummary):
            raise ValueError("invalid_experience_output")
        if not isinstance(summary.text, str) or not summary.text.strip() or len(summary.text) > 1000:
            raise ValueError("invalid_experience_output")
    except (BudgetExhausted, ValueError, TypeError) as exc:
        source, failure = "facts_only_fallback", type(exc).__name__
    if summary is None:
        summary = ExperienceSummary(fact_summary(operator_evidence))
    raw = dataclasses.asdict(evidence)
    # Large diffs live in immutable artifacts; history contains compact factual refs.
    artifact = kernel.archive.write_artifact(
        f"experience/{event['attempt_id']}-input.json", json.dumps(raw, ensure_ascii=False).encode()
    )
    fields = ("run_id", "attempt_id", "tasks", "parent_id", "candidate_id", "status", "evaluations")
    row = {key: raw[key] for key in fields}
    row.update(
        schema_version=1,
        summary=summary.text,
        summary_source=source,
        failure_kind=failure,
        evidence=artifact,
        execution_id=execution_id,
    )
    kernel.journal.event(
        key,
        "experience_recorded",
        experience=row,
        attempt_id=event["attempt_id"],
        artifacts=[artifact],
    )
    _bridge_insight(kernel, row)
    kernel.checkpoint("experience:committed")


def recover_history(kernel):
    if kernel.experience is not None:
        for row in kernel.archive.query(kind="attempt_finished"):
            record_terminal(kernel, row["event"])
        project(kernel)
