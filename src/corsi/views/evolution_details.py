# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read-only resource and cost projections; the Archive remains authoritative."""

from corsi.agents.components import component_for
from corsi.substrate.metering.llm_meter import UsageMeter
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from corsi.views.evolution_evidence import collect_evolution_evidence
from corsi.views.reading_view import reading_directory, scoped_reading


@scoped_reading
def details(directory, report):
    root = reading_directory(directory, sequence=report.get("sequence"))
    store = SnapshotStore(root, FileRules(lambda _: True, "evolution report"), create=False)
    archive = Archive(root, report["run_id"], snapshots={report["run_id"]: store}, read_only=True)
    from corsi.views.usage import committed_facts

    facts = committed_facts(archive, report.get("sequence"))
    roles = {e["evaluation_id"]: e["split"] for e in report["evaluations"]}
    # Read the fixed evaluation plan for usage emitted before a terminal report.
    import hashlib
    import json

    from corsi.substrate.storage._archive_storage import read_regular

    for evaluation_id in {f["context"].get("evaluation_id") for f in facts} - {None} - roles.keys():
        token = hashlib.sha256(repr((report["run_id"], evaluation_id)).encode()).hexdigest()
        value = json.loads(read_regular(root, f"evaluations/{token}/0.json"))
        if value["run_id"] != report["run_id"] or value["evaluation_id"] != evaluation_id:
            raise ValueError("Usage evaluation identity mismatch")
        roles[evaluation_id] = value["split"]
    group_names = ("worker_diagnose", "worker_optimize", "worker_filter", "train", "val", "test", "unclassified")
    groups = {name: [] for name in group_names}
    for fact in facts:
        ctx = fact["context"]
        group = (
            "worker_" + ctx["stage"]
            if ctx["purpose"] == "worker_usage" and ctx.get("stage") in ("diagnose", "optimize", "filter")
            else roles.get(ctx.get("evaluation_id"), "unclassified")
        )
        groups[group if group in groups else "unclassified"].append(fact)
    costs = {}
    for name, selected in groups.items():
        meter = UsageMeter(
            report["run_id"],
            lambda _: None,
            price_file=root / "preparation/prices.yaml",
            currency=report["usage"]["currency"],
            cost_basis=report["usage"]["cost_basis"],
        )
        meter.restore(selected)
        costs[name] = meter.summary()
    changes = []
    if report.get("root_id") and report.get("selected_version"):
        before, after = store.load(report["root_id"]), store.load(report["selected_version"])
        from corsi.agents.components import snapshot_rules

        declarations = snapshot_rules(before.files) if "components.yaml" in before.files else None
        for path in sorted(set(before.files) | set(after.files)):
            if before.files.get(path) != after.files.get(path):
                changes.append(
                    dict(
                        path=path,
                        component=(component_for(path, declarations) or "fixed") if declarations is not None else None,
                        kind="added"
                        if path not in before.files
                        else "deleted"
                        if path not in after.files
                        else "modified",
                    )
                )
    models = sorted(
        {
            (fact["context"]["purpose"], fact.get("provider", ""), fact.get("model", ""))
            for fact in facts
            if fact["context"]["purpose"] in ("target_usage", "worker_usage") and fact.get("model")
        }
    )
    generations = [
        dict(
            attempt_id=node["node_id"],
            snapshot_id=node["snapshot_id"],
            **node["generation"],
            decision_evaluations=node.get("decision_evaluations", []),
            **({"search_decision": node["search_decision"]} if "search_decision" in node else {}),
        )
        for node in report.get("evolution_tree", {}).get("nodes", [])
        if node.get("generation")
    ]
    evidence = collect_evolution_evidence(archive, report)
    return dict(
        cost_groups=costs,
        selected_changes=changes,
        generations=generations,
        selected_evaluation=report.get("selected_evaluation"),
        **({"selected_search": report["selected_search"]} if "selected_search" in report else {}),
        **({"evidence": evidence} if evidence else {}),
        model_identities=[dict(purpose=purpose, provider=provider, model=model) for purpose, provider, model in models],
        budget_semantics="observed soft limit; no hard monetary cap",
        full_skillopt=False,
    )
