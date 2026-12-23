# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Project committed AHE selection and Train attribution."""

from corsi.report.metrics import format_value
from corsi.report.publication import md
from corsi.report.reporting import committed_call_artifact, committed_runtime


def _train_attribution(attempt_id, attribution):
    changes = attribution["changes"]
    return dict(
        attempt_id=attempt_id,
        predicted_fixes=sorted({task for change in changes for task in change["predicted_fixes"]}),
        prediction_hits=sorted({task for change in changes for task in change["actually_fixed"]}),
        undeclared_regressions=attribution["unattributed_regressions"],
        changes=changes,
    )


def collect(archive, report):
    evidence = {}
    selection = committed_runtime(archive, "ahe:validation-selection", sequence=report.get("sequence"))
    if selection:
        evidence["validation_ranking"] = dict(
            metric=selection["metric"], ranking=selection["ranking"], incomplete=selection.get("incomplete", [])
        )

    attributions = []
    for attempt in report["attempts"]:
        attempt_id = attempt["attempt_id"]
        attribution = committed_call_artifact(
            archive, report["call_artifacts"], attempt_id + ":gate", "ahe-attribution"
        )
        if attribution is not None:
            attributions.append(_train_attribution(attempt_id, attribution))
    if attributions:
        evidence["train_attribution"] = attributions
    return evidence


def _attribution_table(rows):
    if not rows:
        return []

    lines = [
        "### Train 归因",
        "",
        "| 尝试 | 命中题数／预测修复题数 | 未声明退化 |",
        "| --- | --- | --- |",
    ]
    for row in rows:
        hits = f"{len(row['prediction_hits'])}/{len(row['predicted_fixes'])}" if row["predicted_fixes"] else "—"
        regressions = "、".join(md(task) for task in row["undeclared_regressions"]) or "无"
        lines.append(f"| {md(row['attempt_id'])} | {hits} | {regressions} |")
    return [*lines, ""]


def _validation_ranking(selection, metrics):
    if not selection:
        return []

    metric = selection["metric"]
    definition = metrics.get(metric, {})
    lines = [
        "### Validation 选版证据",
        "",
        f"| 名次 | 版本 | 评估 | {md(definition.get('label', metric))} |",
        "| --- | --- | --- | --- |",
    ]
    for rank, row in enumerate(selection["ranking"], start=1):
        value = md(format_value(row["score"], definition))
        lines.append(f"| {rank} | `{md(row['snapshot_id'][:12])}` | `{md(row['evaluation_id'])}` | {value} |")
    for row in selection["incomplete"]:
        lines.append(f"| — | `{md(row['snapshot_id'][:12])}` | `{md(row['evaluation_id'])}` | 评估未完成 |")
    return [*lines, ""]


def sections(evidence, metrics):
    return [
        *_attribution_table(evidence.get("train_attribution", ())),
        *_validation_ranking(evidence.get("validation_ranking"), metrics),
    ]
