# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reject repeated visible edits, then compare a shared Train minibatch."""

import random
from typing import ClassVar

from corsi.contracts.evaluation import validate_report
from corsi.contracts.interfaces import FilterOperator
from corsi.contracts.models import Decision
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.orchestration.operator.filter.resource_guard import check_syntax
from corsi.orchestration.operator.shared.score_interpretation import fraction, gain
from corsi.substrate.configuration import ConfigurationError, fields, integer, number
from corsi.substrate.storage.change_summary import summarize_change


class NoveltyAndMinibatchGuard(FilterOperator):
    retry_safe = True
    execution_mode = "in_process"
    requires_candidate_report: ClassVar[bool] = True

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        result = fields(config, {}, ("similarity_threshold", "sample_size", "min_gain", "syntax_check"))
        cls(**result)
        return result

    def __init__(self, similarity_threshold, sample_size, min_gain, syntax_check):
        self.similarity_threshold = fraction(similarity_threshold, "similarity_threshold")
        self.sample_size = integer(sample_size, "sample_size", 1)
        self.min_gain = number(min_gain, "min_gain", 0, inclusive=True)
        if not isinstance(syntax_check, bool):
            raise ConfigurationError("syntax_check", "Expected boolean")
        self.syntax_check = syntax_check

    def _static_check(self, parent, candidate, diff_files, ctx) -> Decision:
        diff_obj_fp = getattr(diff_files, "fingerprint", "")
        files = getattr(diff_files, "files", diff_files)
        state = getattr(ctx, "state", None) if ctx is not None else None
        if state is not None:
            prior_records = state.records(
                tiers=("scratch", "retained"),
                origin_parent_id=parent.snapshot_id,
            )
            current_tokens: set[str] | None = None
            for rec in prior_records:
                if rec.snapshot_id == candidate.snapshot_id:
                    if rec.tier == "retained" or rec.outcome != "in_progress" or rec.gate_summary is not None:
                        return Decision(
                            False,
                            f"Repeated change; snapshot {rec.snapshot_id} (already {rec.outcome})",
                            action="abort_proposal",
                        )
                    continue
                if diff_obj_fp and rec.diff_fingerprint and rec.diff_fingerprint == diff_obj_fp:
                    return Decision(
                        False,
                        f"Repeated change; diff fingerprint matching {rec.snapshot_id}",
                        action="abort_proposal",
                    )
                if self.similarity_threshold >= 1.0 or not rec.diff_fingerprint:
                    continue
                if current_tokens is None:
                    current_tokens = set(summarize_change(parent, candidate, files, {}).tokens)
                try:
                    prev_view = state.view(rec.snapshot_id)
                    prev_diff = state.diff(rec.snapshot_id, against=parent.snapshot_id)
                except KeyError:
                    continue
                old_tokens = set(summarize_change(parent, prev_view, prev_diff.files, {}).tokens)
                union = current_tokens | old_tokens
                if not union:
                    continue
                similarity = len(current_tokens & old_tokens) / len(union)
                if similarity >= self.similarity_threshold:
                    return Decision(
                        False,
                        f"Repeated change; similarity={similarity}",
                        action="abort_proposal",
                    )
        if self.syntax_check:
            verdict = check_syntax(parent, candidate, files)
            if not verdict.accepted:
                return Decision(False, verdict.reason, action="reject")
        return Decision(True, "Static novelty and syntax checks passed", action="accept")

    def probe_task_ids(self, parent, candidate, rollout, *, ctx=None, diff_files=()) -> tuple[str, ...]:
        """Return deterministic Train minibatch task IDs only after static novelty/syntax checks pass."""
        if not self._static_check(parent, candidate, diff_files, ctx).accepted:
            return ()
        report = getattr(rollout, "report", rollout)
        if not isinstance(report, dict) or "conditions" not in report:
            return ()
        tasks = [task[0] for task in report["conditions"]["tasks"]]
        if not tasks:
            return ()
        seed = ctx.config.get("seed", 0) if ctx is not None and ctx.config else 0
        return tuple(sorted(random.Random(seed).sample(tasks, min(self.sample_size, len(tasks)))))

    def run(self, request, ctx):
        """Orthogonal static novelty/syntax + optional minibatch comparison (zero ``ctx.probe``)."""
        if type(self).check is not NoveltyAndMinibatchGuard.check:
            return super().run(request, ctx)
        parent = request.parent
        candidate = request.candidate
        diff_obj = getattr(request, "diff", ())
        static = self._static_check(parent, candidate, diff_obj, ctx)
        if not static.accepted:
            return static
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        candidate_report = getattr(request, "candidate_report", None)
        if candidate_report is not None and isinstance(report, dict) and "conditions" in report:
            tasks = [task[0] for task in report["conditions"]["tasks"]]
            seed = ctx.config.get("seed", 0) if ctx.config else 0
            batch = tuple(sorted(random.Random(seed).sample(tasks, min(self.sample_size, len(tasks)))))
            if not batch:
                raise InvalidEvaluationResult("Train minibatch comparison requires a nonempty batch")
            decision = self._compare_reports(parent, candidate, [report, candidate_report], batch, ctx)
            return Decision(decision.accepted, decision.reason, action="accept" if decision.accepted else "reject")
        return static

    def check(self, parent, candidate, diff, rollout, ctx, *, candidate_report=None):
        summary = summarize_change(parent, candidate, diff, rollout["conditions"])
        state = getattr(ctx, "state", None)
        if state is not None:
            seen_fps = state.seen_diff_fingerprints()
            if summary.fingerprint and summary.fingerprint in seen_fps:
                return Decision(False, "Repeated change; similarity=1.0")
        if self.syntax_check:
            decision = check_syntax(parent, candidate, diff)
            if not decision.accepted:
                return decision
        if candidate_report is not None:
            tasks = [task[0] for task in rollout["conditions"]["tasks"]]
            batch = tuple(
                sorted(random.Random(ctx.config.get("seed", 0)).sample(tasks, min(self.sample_size, len(tasks))))
            )
            if not batch:
                raise InvalidEvaluationResult("Train minibatch comparison requires a nonempty batch")
            return self._compare_reports(parent, candidate, [rollout, candidate_report], batch, ctx)
        return Decision(True, "Static novelty and syntax checks passed")

    def _accept_improvement(self, improvement, ctx):
        return improvement >= self.min_gain

    def _compare_reports(self, parent, candidate, reports, batch, ctx):
        parent_report, cand_report = reports
        batch_set = set(batch)
        for report, snapshot in ((parent_report, parent.snapshot_id), (cand_report, candidate.snapshot_id)):
            validate_report(report)
            if report["snapshot_id"] != snapshot or report["split"] != "train":
                raise InvalidEvaluationResult("Invalid Train probe association or coverage")
            if not report["complete"]:
                raise InvalidEvaluationResult("Train probe failed; no improvement decision is available")
        parent_covered = {t[0] for t in parent_report["conditions"]["tasks"]}
        cand_covered = {t[0] for t in cand_report["conditions"]["tasks"]}
        if cand_covered != batch_set or not batch_set.issubset(parent_covered):
            raise InvalidEvaluationResult("Invalid Train probe association or coverage")
        if any(item["status"] != "graded" for item in cand_report["items"]):
            raise InvalidEvaluationResult("Train probe failed; no improvement decision is available")
        parent_batch_items = [item for item in parent_report["items"] if item["task_id"] in batch_set]
        if not parent_batch_items or any(item["status"] != "graded" for item in parent_batch_items):
            raise InvalidEvaluationResult("Train probe failed; no improvement decision is available")
        p_cond = parent_report["conditions"]
        c_cond = cand_report["conditions"]
        if {k: v for k, v in p_cond.items() if k != "tasks"} != {k: v for k, v in c_cond.items() if k != "tasks"}:
            raise InvalidEvaluationResult("Incomparable Train probe conditions")
        if sorted(t for t in p_cond["tasks"] if t[0] in batch_set) != sorted(c_cond["tasks"]):
            raise InvalidEvaluationResult("Incomparable Train probe conditions")
        if parent_covered == batch_set:
            parent_ref = parent_report
        else:
            parent_ref = {
                "metrics": {
                    m: sum(item["scores"][m] for item in parent_batch_items) / len(parent_batch_items)
                    for m in p_cond["metrics"]
                }
            }
        improvement = gain(cand_report, parent_ref, ctx)
        return Decision(self._accept_improvement(improvement, ctx), f"Train minibatch gain={improvement}")
