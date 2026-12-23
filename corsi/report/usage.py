# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explain deterministic grading without rewriting the authoritative ledger."""

import json

from corsi.report.reading_view import reading_directory, scoped_reading
from corsi.report.reporting import committed_prepared, open_committed_archive
from corsi.substrate.sandbox.audit import valid_role_usage
from corsi.substrate.storage._archive_storage import read_regular


def explain(usage, facts, grading_metering):
    policy = grading_metering or {}
    selected = []
    if policy.get("mode") == "none" and policy.get("no_model") is True:
        grades = [fact for fact in facts if fact.get("context", {}).get("purpose") == "grading_usage"]

        def scope(fact):
            context = fact["context"]
            return (
                fact.get("scope_id"),
                context.get("evaluation_id"),
                context.get("snapshot_id"),
                context.get("task_id"),
            )

        detailed = {
            scope(fact) for fact in grades if fact.get("granularity") == "detail" and fact.get("scope_id") is not None
        }
        selected = []
        for fact in grades:
            if fact.get("metering") != "none":
                continue
            if fact.get("granularity") == "aggregate" and scope(fact) in detailed:
                continue
            selected.append(fact)

    def incomplete_cost(fact):
        field = "provider_cost" if usage.get("cost_basis") == "provider" else "estimate"
        cost = fact.get(field) or {}
        return (
            cost.get("amount") is None
            or cost.get("currency") != usage.get("currency")
            or not cost.get("complete", True)
        )

    roles = {}
    for fact in facts:
        attribution = fact.get("role_usage", {})
        if not valid_role_usage(attribution):
            continue
        for role, row in attribution.items():
            phase = fact["context"]["stage"]
            model = row.get("model", fact.get("model") or "")
            summary = roles.setdefault(
                (phase, role, model),
                dict(
                    stage=phase,
                    role=role,
                    model=model,
                    call_count=0,
                    complete=True,
                    input_tokens=None,
                    output_tokens=None,
                ),
            )
            summary["call_count"] += row["call_count"]
            summary["complete"] &= row["complete"]
            for key in ("input_tokens", "output_tokens"):
                if row[key] is not None:
                    summary[key] = (summary[key] or 0) + row[key]
    return dict(
        deterministic_grading_records=len(selected),
        **({"model_roles": [summary for _, summary in sorted(roles.items())]} if roles else {}),
        incomplete_usage=max(0, usage.get("incomplete_usage", 0) - sum(not f["usage"]["complete"] for f in selected)),
        unknown_call_counts=max(
            0,
            usage.get("unknown_call_counts", 0) - sum(f.get("call_count") is None for f in selected),
        ),
        incomplete_cost=max(0, usage.get("incomplete_cost", 0) - sum(incomplete_cost(fact) for fact in selected)),
    )


def committed_facts(archive, sequence):
    """The reading projection must not outrun the report's committed prefix."""
    facts = []
    for row in archive.query(kind="usage_recorded"):
        if sequence is not None and row["sequence"] > sequence:
            continue
        for artifact in row["event"]["artifacts"]:
            facts.append(json.loads(read_regular(archive.directory, artifact["path"])))
    return facts


@scoped_reading
def interpretation(directory, report):
    if "usage_context" in report:
        return report["usage_context"]
    directory = reading_directory(directory, sequence=report.get("sequence"))
    archive = open_committed_archive(directory, run_id=report["run_id"])
    prepared = committed_prepared(archive)
    return explain(
        report["usage"],
        committed_facts(archive, report.get("sequence")),
        prepared["conditions"].get("grading_metering") if prepared else None,
    )
