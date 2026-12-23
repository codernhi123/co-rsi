# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
from collections import Counter

from corsi.contracts.models import Decision
from corsi.kernel.evaluation.facts import task_scores
from corsi.orchestration.operator.gate.simple_hillclimb_gate import SimpleHillclimbGate


class AHEAttributionGate(SimpleHillclimbGate):
    @staticmethod
    def decide(candidate_val, parent_val, ctx):
        metric = ctx.config["primary_metric"]
        report = verdicts(
            ctx.inputs["manifest"],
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
