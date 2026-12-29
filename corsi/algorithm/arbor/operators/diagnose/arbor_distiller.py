# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Standalone Arbor insight distiller ReadOperator emitting 4-lock Insight tuples."""

from __future__ import annotations

import re
from typing import Any, ClassVar, Literal

from corsi.algorithm.arbor import prompt_templates
from corsi.algorithm.arbor.operators.diagnose._llm import invoke_json_with_retry
from corsi.contracts.models import CandidateRecord, Insight, OperatorContext
from corsi.orchestration.search.queries import failed_scratch_for_parent

_STRIP_FENCES_RE = re.compile(r"```.*?```", re.DOTALL)


def _sanitize_summary(text: str, *, limit: int = 480) -> str:
    cleaned = _STRIP_FENCES_RE.sub(" ", text or "")
    cleaned = cleaned.replace("{", "(").replace("}", ")").replace("[", "(").replace("]", ")")
    cleaned = " ".join(cleaned.split())
    if not cleaned:
        cleaned = "Avoid repeating the failed change pattern observed on Train."
    return cleaned[:limit]


def _extract_focus_paths(record: CandidateRecord) -> tuple[str, ...]:
    if record.focus_paths:
        return tuple(record.focus_paths)
    return ("*",)


def _deterministic_insight(record: CandidateRecord) -> Insight:
    reason = ""
    if record.filter_trail:
        reason = record.filter_trail[-1].reason
    elif record.gate_summary is not None:
        reason = (
            record.gate_summary.reason
            or record.gate_summary.action
            or ("accepted" if record.gate_summary.accepted else "rejected")
        )
    elif record.outcome == "failed_rollout":
        reason = "rollout failed on Train tasks"
    intent = record.intent or "candidate edit"
    summary = _sanitize_summary(
        f"Attempt on {record.origin_parent_id[:12]} ended as {record.outcome}: {intent}. "
        f"Reason: {reason or 'no measurable gain'}."
    )
    return Insight(
        kind="pitfall",
        scope_globs=_extract_focus_paths(record),
        summary=summary,
        evidence_ids=(record.snapshot_id,),
    )


class ArborDistiller:
    """Distill Arbor node outcomes or failed scratch attempts into 4-lock Insights."""

    permission: ClassVar[Literal["readonly"]] = "readonly"
    execution_mode: ClassVar[Literal["in_process", "subprocess"]] = "subprocess"
    writes_insights: ClassVar[bool] = True
    required_capabilities: ClassVar[tuple[str, ...]] = ("llm",)
    implementation_dependencies = (prompt_templates,)
    train_only_context = True

    def __init__(self, *, max_insights: int = 3, max_attempts: int = 3) -> None:
        self.max_insights = max(1, int(max_insights))
        self.max_attempts = max(1, int(max_attempts))

    def _run_llm_distill(self, req: dict[str, Any], ctx: OperatorContext) -> tuple[Insight, ...]:
        max_attempts = int(
            req.get("coordinator_max_attempts")
            if req.get("coordinator_max_attempts") is not None
            else self.max_attempts
        )
        raw_ids = tuple(str(x) for x in (req.get("evidence_ids") or ()) if x)
        parent = req.get("parent")
        if not raw_ids:
            snap_id = str(getattr(parent, "snapshot_id", "") or req.get("parent_id") or "")
            if snap_id:
                raw_ids = (snap_id,)
        kind = str(req.get("kind") or "pitfall")
        if kind not in ("pattern", "pitfall", "hypothesis"):
            kind = "pitfall"
        scope_globs = tuple(str(x) for x in (req.get("scope_globs") or ("*",))) or ("*",)
        user_prompt = prompt_templates.DISTILL_USER_TEMPLATE.format(
            node_id=str(req.get("node_id") or ""),
            hypothesis=str(req.get("hypothesis") or ""),
            ancestor_insights=str(req.get("ancestor_insights") or "(none)"),
            diff_summary=str(req.get("diff_summary") or "(no diff recorded)"),
            primary_metric=str(req.get("primary_metric") or "score"),
            metric_direction=str(req.get("metric_direction") or "maximize"),
            trunk_score=req.get("trunk_score"),
            candidate_score=req.get("candidate_score"),
            signed_gain=req.get("signed_gain"),
            graded_count=int(req.get("graded_count") or 0),
            total_count=int(req.get("total_count") or 0),
            trace_excerpt=str(req.get("trace_excerpt") or "(no traces)"),
        )
        parsed, raw_reply = invoke_json_with_retry(
            ctx,
            "arbor-distill",
            prompt_templates.DISTILL_SYSTEM_PROMPT,
            user_prompt,
            max_attempts,
        )
        if parsed is None:
            fallback_result = (
                f"Train score={req.get('candidate_score')} vs trunk={req.get('trunk_score')} "
                f"(gain={req.get('signed_gain')})."
            )
            fallback_insight = (raw_reply or fallback_result).strip()[:500]
            payload = {"result": fallback_result, "insight": fallback_insight}
        else:
            payload = {
                "result": str(parsed.get("result") or "").strip()
                or f"Train score={req.get('candidate_score')} (gain={req.get('signed_gain')}).",
                "insight": str(parsed.get("insight") or "").strip()
                or str(parsed.get("result") or "").strip()
                or "Experiment completed; inspect score delta for direction quality.",
            }
        if ctx.record is not None:
            ctx.record("arbor-distill", payload)
        if not raw_ids:
            return ()
        return (
            Insight(
                kind=kind,  # type: ignore[arg-type]
                scope_globs=scope_globs,
                summary=_sanitize_summary(payload["insight"]),
                evidence_ids=raw_ids,
            ),
        )

    def run(self, request: object, ctx: OperatorContext) -> tuple[Insight, ...]:
        """Return validated Insight objects anchored to real snapshot IDs."""
        if isinstance(request, dict):
            wants_llm = bool(request.get("hypothesis")) and bool(request.get("use_llm", True)) and ctx.llm is not None
            if request.get("mode") == "llm_distill" or wants_llm:
                return self._run_llm_distill(request, ctx)
        if isinstance(request, dict) and request.get("factual_result"):
            raw_ids = tuple(str(x) for x in (request.get("evidence_ids") or ()) if x)
            if not raw_ids and request.get("parent_id"):
                raw_ids = (str(request["parent_id"]),)
            if not raw_ids:
                return ()
            kind = str(request.get("kind") or "pitfall")
            if kind not in ("pattern", "pitfall", "hypothesis"):
                kind = "pitfall"
            scope_globs = tuple(str(x) for x in (request.get("scope_globs") or ("*",))) or ("*",)
            return (
                Insight(
                    kind=kind,  # type: ignore[arg-type]
                    scope_globs=scope_globs,
                    summary=_sanitize_summary(str(request["factual_result"])),
                    evidence_ids=raw_ids,
                ),
            )
        scratch_records: tuple[CandidateRecord, ...] = ()
        if isinstance(request, dict) and request.get("scratch_records"):
            scratch_records = tuple(request.get("scratch_records") or ())
        elif ctx.state is not None:
            parent_id = request.get("parent_id", "") if isinstance(request, dict) else ""
            if parent_id:
                scratch_records = failed_scratch_for_parent(ctx.state, str(parent_id), limit=self.max_insights)
        if not scratch_records:
            return ()
        limit = self.max_insights
        selected = scratch_records[-limit:]
        use_llm = bool(request.get("use_llm", True)) if isinstance(request, dict) else True
        if use_llm and ctx.llm is not None and hasattr(ctx.llm, "ask"):
            evidence_ids = tuple(rec.snapshot_id for rec in selected)
            scope_globs_list: list[str] = []
            lines: list[str] = []
            for rec in selected:
                for path in _extract_focus_paths(rec):
                    if path not in scope_globs_list:
                        scope_globs_list.append(path)
                tail = rec.filter_trail[-1].reason if rec.filter_trail else rec.outcome
                lines.append(f"intent={rec.intent}; outcome={rec.outcome}; reason={tail}")
            prompt = (
                "Write one plain-text lesson (no JSON, no braces, under 400 chars) "
                "summarizing why these attempts failed:\n" + "\n".join(lines)
            )
            raw = str(ctx.llm.ask(prompt))
            return (
                Insight(
                    kind="pitfall",
                    scope_globs=tuple(scope_globs_list) or ("*",),
                    summary=_sanitize_summary(raw),
                    evidence_ids=evidence_ids,
                ),
            )
        return tuple(_deterministic_insight(rec) for rec in selected)
