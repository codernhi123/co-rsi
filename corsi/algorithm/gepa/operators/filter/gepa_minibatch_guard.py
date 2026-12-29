# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GEPA screening reuses the parent's reflection rollout and common report checks."""

import json
from typing import ClassVar

from corsi.contracts.models import Decision
from corsi.orchestration.operator.filter.novelty_and_minibatch_guard import NoveltyAndMinibatchGuard
from corsi.orchestration.operator.filter.resource_guard import check_candidate_values
from corsi.substrate.configuration import fields


class GEPAMinibatchGuard(NoveltyAndMinibatchGuard):
    comparison_inputs = True
    requires_candidate_report: ClassVar[bool] = True
    execution_mode = "in_process"

    @classmethod
    def normalize_config(cls, config, *, base_dir):
        return fields(config, {})

    def __init__(self):
        super().__init__(similarity_threshold=1, sample_size=3, min_gain=0, syntax_check=False)

    @staticmethod
    def _accept_improvement(improvement, ctx):
        criterion = json.loads(ctx.config["population"])["acceptance_criterion"]
        return improvement > 0 if criterion == "strict_improvement" else improvement >= 0

    @staticmethod
    def probe_task_ids(
        parent,
        candidate,
        rollout,
        *,
        ctx=None,
        diff_files=(),
        candidate_values=None,
        reference_values=(),
    ) -> tuple[str, ...]:
        """Return Train minibatch task IDs only after duplicate/value screening passes."""
        del parent, candidate, ctx, diff_files
        if candidate_values is not None:
            if not check_candidate_values(
                candidate_values=candidate_values,
                reference_values=reference_values,
            ).accepted:
                return ()
        report = getattr(rollout, "report", rollout)
        if not isinstance(report, dict) or "conditions" not in report:
            return ()
        return tuple(sorted(task[0] for task in report["conditions"]["tasks"]))

    def run(self, request, ctx):
        """Orthogonal filter check; compares Train minibatch reports from typed FilterInput fields."""
        candidate_values = getattr(request, "candidate_values", None)
        reference_values = getattr(request, "reference_values", ())
        if candidate_values is not None:
            decision = check_candidate_values(
                candidate_values=candidate_values,
                reference_values=reference_values,
            )
            if not decision.accepted:
                return Decision(False, decision.reason, action="reject")
        rollout = getattr(request, "rollout", None)
        report = getattr(rollout, "report", rollout)
        candidate_report = getattr(request, "candidate_report", None)
        if candidate_report is not None and isinstance(report, dict) and "conditions" in report:
            batch = tuple(sorted(task[0] for task in report["conditions"]["tasks"]))
            decision = self._compare_reports(
                request.parent,
                request.candidate,
                [report, candidate_report],
                batch,
                ctx,
            )
            return Decision(decision.accepted, decision.reason, action="accept" if decision.accepted else "reject")
        criterion = "strict_improvement"
        raw_pop = ctx.config.get("population")
        if isinstance(raw_pop, str) and raw_pop.strip():
            criterion = json.loads(raw_pop).get("acceptance_criterion", criterion)
        if ctx.state is not None:
            try:
                parent_rec = ctx.state.record(request.parent.snapshot_id)
                cand_rec = ctx.state.record(request.candidate.snapshot_id)
            except KeyError:
                parent_rec = None
                cand_rec = None
            has_parent = parent_rec is not None and bool(parent_rec.train_metrics)
            has_cand = cand_rec is not None and bool(cand_rec.train_metrics)
            if has_parent and has_cand:
                metric = ctx.config.get("primary_metric") or next(iter(parent_rec.train_metrics))
                parent_score = parent_rec.train_metrics.get(metric)
                cand_score = cand_rec.train_metrics.get(metric)
                if parent_score is not None and cand_score is not None:
                    direction = ctx.config.get("direction", "maximize")
                    sign = -1.0 if direction == "minimize" else 1.0
                    improvement = sign * (float(cand_score) - float(parent_score))
                    accepted = improvement > 0 if criterion == "strict_improvement" else improvement >= 0
                    return Decision(
                        accepted,
                        f"GEPA train gain={improvement}",
                        action="accept" if accepted else "reject",
                    )
        return Decision(True, "GEPA static filter passed", action="accept")

    def compare_minibatch(self, parent, candidate, parent_report, candidate_report, batch, ctx):
        """Compare parent and candidate Train minibatch reports without ``ctx.probe``."""
        return self._compare_reports(parent, candidate, [parent_report, candidate_report], batch, ctx)

    def check(
        self,
        parent,
        candidate,
        diff,
        rollout,
        ctx,
        *,
        candidate_values=None,
        reference_values=(),
        candidate_report=None,
    ):
        del diff
        decision = check_candidate_values(
            candidate_values=candidate_values,
            reference_values=reference_values,
        )
        if not decision.accepted:
            return decision
        if candidate_report is None:
            return Decision(True, "GEPA static filter passed")
        batch = tuple(sorted(task[0] for task in rollout["conditions"]["tasks"]))
        return self._compare_reports(parent, candidate, [rollout, candidate_report], batch, ctx)
