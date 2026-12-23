# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Select evidence projections using public Recipe bindings."""


def collect_evolution_evidence(archive, report):
    recipe = report.get("recipe", {})
    ahe = recipe.get("orchestrator") == "ahe"
    evidence = {}
    if ahe:
        from corsi.report.ahe_evidence import collect as ahe_evidence

        evidence.update(ahe_evidence(archive, report))
    if (recipe.get("grader") or "").partition(":")[0] == "swebench":
        from corsi.report.swebench_evidence import collect as swebench_evidence
        from corsi.report.swebench_evidence import uses_trace_manifest

        if ahe or uses_trace_manifest(report.get("operators", {})):
            attributed_attempts = {row["attempt_id"] for row in evidence.get("train_attribution", ())}
            evidence.update(swebench_evidence(archive, report, attributed_attempts))
    return evidence
