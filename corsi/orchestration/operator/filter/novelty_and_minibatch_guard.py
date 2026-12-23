# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Reject repeated visible edits, then compare a shared Train minibatch."""

import random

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
    required_capabilities = ("probe",)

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

    def check(self, parent, candidate, diff, rollout, ctx):
        summary = summarize_change(parent, candidate, diff, rollout["conditions"])
        current = set(summary.tokens)
        for previous in ctx.history:
            if (previous.parent_id, previous.conditions_id) != (
                summary.parent_id,
                summary.conditions_id,
            ):
                continue
            old = set(previous.tokens)
            similarity = len(current & old) / len(current | old) if current | old else 1.0
            if previous.fingerprint == summary.fingerprint or similarity >= self.similarity_threshold:
                return Decision(False, f"Repeated change; similarity={similarity}")
        if self.syntax_check:
            decision = check_syntax(parent, candidate, diff)
            if not decision.accepted:
                return decision
        if ctx.probe is None:
            raise ValueError("Managed TrainProbe is required")
        tasks = [task[0] for task in rollout["conditions"]["tasks"]]
        batch = tuple(sorted(random.Random(ctx.config.get("seed", 0)).sample(tasks, min(self.sample_size, len(tasks)))))
        if not batch:
            raise InvalidEvaluationResult("Train probe requires a nonempty batch")
        reports = [ctx.probe.run(snapshot, batch) for snapshot in (parent.snapshot_id, candidate.snapshot_id)]
        return self._compare_reports(parent, candidate, reports, batch, ctx)

    def _accept_improvement(self, improvement, ctx):
        return improvement >= self.min_gain

    def _compare_reports(self, parent, candidate, reports, batch, ctx):
        for report, snapshot in zip(reports, (parent.snapshot_id, candidate.snapshot_id), strict=True):
            validate_report(report)
            matches_source = report["snapshot_id"] == snapshot and report["split"] == "train"
            covered_tasks = {t[0] for t in report["conditions"]["tasks"]}
            if not matches_source or not report["complete"] or covered_tasks != set(batch):
                raise InvalidEvaluationResult("Invalid Train probe association or coverage")
            if any(item["status"] != "graded" for item in report["items"]):
                raise InvalidEvaluationResult("Train probe failed; no improvement decision is available")
        if reports[0]["conditions"] != reports[1]["conditions"]:
            raise InvalidEvaluationResult("Incomparable Train probe conditions")
        improvement = gain(reports[1], reports[0], ctx)
        return Decision(self._accept_improvement(improvement, ctx), f"Train minibatch gain={improvement}")
