# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from collections import Counter
from collections.abc import Mapping

from corsi.contracts.models import Decision, ValScore
from corsi.contracts.validation import InvalidEvaluationResult
from corsi.kernel.evaluation.facts import task_scores
from corsi.orchestration.operator.gate.simple_hillclimb_gate import SimpleHillclimbGate


def _extract_conditions_id(value):
    if isinstance(value, ValScore):
        return value.conditions_id
    if isinstance(value, Mapping):
        cond = value.get("conditions")
        if isinstance(cond, Mapping) and cond.get("conditions_id"):
            return str(cond["conditions_id"])
        return str(value.get("conditions_id") or "")
    return ""


def _as_attribution_report(value, primary_metric):
    if not isinstance(value, ValScore):
        return value
    conditions = {"conditions_id": value.conditions_id}
    if primary_metric is not None:
        conditions["primary_metric"] = primary_metric
    items = (
        [
            {"task_id": task_id, "scores": {primary_metric: score}}
            for task_id, score in value.per_task_scores.items()
        ]
        if primary_metric is not None and value.per_task_scores
        else []
    )
    return {
        "snapshot_id": value.snapshot_id,
        "evaluation_id": value.evaluation_id,
        "split": "val",
        "complete": True,
        "metrics": dict(value.metrics),
        "conditions": conditions,
        "items": items,
    }


class AHEAttributionGate(SimpleHillclimbGate):
    def run(self, request, ctx):
        manifest = (getattr(request, "stage_notes", None) or {}).get("manifest")
        cand_val = request.candidate_val
        parent_val = request.parent_val
        if isinstance(cand_val, ValScore) or isinstance(parent_val, ValScore):
            cand_cond = _extract_conditions_id(cand_val)
            parent_cond = _extract_conditions_id(parent_val)
            if (cand_cond or parent_cond) and cand_cond != parent_cond:
                raise InvalidEvaluationResult("Candidate and parent validation conditions_id mismatch")
        metric = ctx.config.get("primary_metric") if ctx.config else None
        return self.decide(
            _as_attribution_report(cand_val, metric),
            _as_attribution_report(parent_val, metric),
            ctx,
            manifest=manifest,
        )

    @staticmethod
    def decide(candidate_val, parent_val, ctx, *, manifest=None):
        if manifest is None:
            raise ValueError("AHEAttributionGate requires manifest")
        metric = ctx.config["primary_metric"]
        report = verdicts(
            manifest,
            task_scores(parent_val, metric),
            task_scores(candidate_val, metric),
        )
        ctx.record("ahe-attribution", report)
        totals = Counter(change["verdict"] for change in report["changes"])
        verdict_summary = ", ".join(f"{count} {verdict}" for verdict, count in sorted(totals.items()))
        return Decision(True, f"Retained evaluated AHE edit ({verdict_summary})")


def verdicts(manifest, before, after):
    tasks = {}
    for task in sorted(before.keys() | after.keys()):
        first, second = before.get(task, 0), after.get(task, 0)
        flip = "fail_to_pass" if first <= 0 < second else "pass_to_fail" if first > 0 >= second else "unchanged"
        tasks[task] = dict(before=first, after=second, delta=second - first, flip=flip)
    fixed = {t for t, row in tasks.items() if row["flip"] == "fail_to_pass"}
    regressed = {t for t, row in tasks.items() if row["flip"] == "pass_to_fail"}
    changes, declared = [], set()
    for change in manifest["changes"]:
        predicted, risks = set(change["predicted_fix_tasks"]), set(change["risk_tasks"])
        declared |= risks
        realized, repaired = risks & regressed, predicted & fixed
        if realized:
            verdict = "MIXED" if repaired else "HARMFUL"
        elif predicted and repaired == predicted:
            verdict = "EFFECTIVE"
        else:
            verdict = "PARTIALLY_EFFECTIVE" if repaired else "INEFFECTIVE"
        changes.append(
            dict(
                path=change["path"],
                predicted_fixes=sorted(predicted),
                actually_fixed=sorted(repaired),
                still_failed=sorted(predicted - fixed),
                predicted_risks=sorted(risks),
                risk_realized=sorted(realized),
                verdict=verdict,
            )
        )
    return dict(tasks=tasks, changes=changes, unattributed_regressions=sorted(regressed - declared))
