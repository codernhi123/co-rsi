# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read committed run facts without preparing or executing runtime components."""

import json
from collections import Counter
from pathlib import Path, PurePosixPath

from corsi.contracts.evaluation import scored_task_execution_failure
from corsi.contracts.recipe import orchestrator_display_name
from corsi.report.metrics import declaration, formatted_scores
from corsi.report.records import binary_score
from corsi.substrate.metering.llm_meter import UsageMeter, UsageRecorder
from corsi.substrate.storage._archive_storage import read_regular
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


def _failure_cause(item, conditions):
    if scored_task_execution_failure(conditions, item):
        return item["failure_kind"]
    for call in reversed(item["calls"]):
        if call.get("error"):
            output = call.get("failure_facts", {}).get("output")
            if isinstance(output, dict):
                return output.get("failure_kind")
            return None
    return None


def _settled_task_failure(conditions, item):
    if scored_task_execution_failure(conditions, item):
        return True
    facts = item["calls"][-1].get("failure_facts") or {}
    output = facts.get("output") or {}
    if facts.get("http_status") or not isinstance(output, dict):
        return False
    return output.get("failure_kind") in ("output_limit", "filtered", "task_exit")


def _task_execution_failures_only(report):
    if (report["split"], report["complete"], report.get("missing_policy")) != ("test", False, "failure_score"):
        return False
    if not 0 < report["valid"] < report["planned"] == report["denominator"]:
        return False
    if report["valid"] + report["errors"] != report["planned"]:
        return False
    return all(
        not item.get("evidence_incomplete")
        and (
            item["status"] == "graded"
            or (
                (item["status"], item.get("failed_stage")) == ("error", "execute")
                and item.get("failure_kind") not in ("configuration", "facility")
                and item["calls"]
                and not any(call.get("fatal") for call in item["calls"])
                and item["calls"][-1].get("stage") == "execute"
                and not item["calls"][-1].get("cancelled")
                and _settled_task_failure(report["conditions"], item)
            )
        )
        for item in report["items"]
    )


def _evaluation_report(directory, event):
    path = event.get("metadata", {}).get("report_path")
    if not path:
        return None
    if not any(ref["path"] == path for ref in event["artifacts"]):
        raise ValueError("Evaluation report is not a committed artifact")
    fact = json.loads(read_regular(directory, path))
    if not isinstance(fact, dict) or fact.get("kind") != "report":
        raise ValueError("Evaluation report does not identify a report fact")
    report = fact["report"]
    if (report["run_id"], report["evaluation_id"], report["snapshot_id"], report["split"]) != (
        event["run_id"],
        event["evaluation_id"],
        event["snapshot"]["snapshot_id"],
        event["purpose"],
    ):
        raise ValueError("Evaluation report has the wrong run, evaluation, snapshot or split")
    return report


def open_committed_archive(directory, *, run_id=None):
    from corsi.kernel.state.run import validate

    directory = Path(directory).resolve()
    if not directory.is_dir():
        raise FileNotFoundError(directory)
    validate(directory, None)
    with (directory / "archive.jsonl").open("rb") as stream:
        first = stream.readline()
    if not first.endswith(b"\n"):
        raise ValueError("No committed run identity")
    try:
        recorded_id = json.loads(first)["event"]["run_id"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("No readable committed run identity") from exc
    if run_id is not None and run_id != recorded_id:
        raise ValueError("Report belongs to another run")
    snapshots = {}
    if (directory / "snapshots").is_dir():
        snapshots[recorded_id] = SnapshotStore(directory, FileRules(lambda _: True, "report"), create=False)
    return Archive(directory, recorded_id, snapshots=snapshots, read_only=True)


def committed_call_artifact(archive, call_artifacts, call, name):
    for ref in call_artifacts.get(call, ()):
        if PurePosixPath(ref["path"]).name == name + ".json":
            archive.validate_artifacts([ref])
            return json.loads(read_regular(archive.directory, ref["path"]))
    return None


def committed_runtime(archive, key, *, sequence=None):
    for row in archive.query(kind="runtime_recorded"):
        if sequence is not None and row["sequence"] > sequence:
            break
        event = row["event"]
        if event.get("metadata", {}).get("key") == key:
            reference = event["artifacts"][0]
            return json.loads(read_regular(archive.directory, reference["path"]))
    return None


def committed_prepared(archive):
    value = committed_runtime(archive, "recipe:benchmark")
    if value is not None and value.get("schema_version") != 2:
        raise ValueError("Expected PreparedBenchmark schema version 2")
    return value


def prepared_declaration(prepared, identity):
    if prepared is None:
        return {}
    public = declaration(prepared["conditions"])
    execution = prepared["conditions"].get("execution", {})
    grading = prepared["conditions"].get("grading", {})
    for source, key in (
        (execution, "variant"),
        (execution, "fixed_operator"),
        (grading, "suite_policy"),
    ):
        if key in source:
            public[key] = source[key]
    selected = identity["config"].get("evaluation", {}).get("primary_metric")
    if selected is not None:
        if selected not in public["metrics"]:
            raise ValueError("Configured primary metric is absent from committed Benchmark")
        public["primary_metric"] = selected
    return public


def run_directory(root):
    root = Path(root)
    return root if (root / "archive.jsonl").is_file() else root / "run"


def committed_evaluation(root, report, evaluation_id):
    from corsi.report.reading_view import reading_directory

    directory = reading_directory(run_directory(root), sequence=report.get("sequence"))
    archive = open_committed_archive(directory, run_id=report["run_id"])
    return archive_evaluation(archive, evaluation_id)


def archive_evaluation(archive, evaluation_id):
    """Read the evaluation report identified by a committed Archive event."""
    record = archive.evaluation(evaluation_id)
    if record is None:
        return None
    return _evaluation_report(archive.directory, record["event"])


def _train_batches(archive, rows, evaluations):
    """Count completed Rollouts using their committed evaluation or same-run reuse reference."""
    local = {e["evaluation_id"]: e for e in evaluations if e["split"] == "train" and e["invocation"] == "kernel"}
    by_call = {}
    references = {}
    completed = {}
    for row in rows:
        event = row["event"]
        call = event.get("call_id")
        if event["kind"] == "evaluation_recorded" and event["evaluation_id"] in local:
            if local[event["evaluation_id"]].get("complete"):
                by_call[call] = event["evaluation_id"]
        elif event["kind"] == "runtime_recorded":
            key = event["metadata"].get("key", "")
            if key.endswith(":rollout-reference"):
                references[key] = event
        elif event["kind"] == "call_result" and event["status"] == "completed":
            attempt = event.get("attempt_id")
            if attempt and call == f"{attempt}:rollout":
                completed[call] = attempt

    result = []
    for call, attempt in completed.items():
        reference = references.get(call + "-reference")
        if call not in by_call and reference is not None:
            ref = json.loads(read_regular(archive.directory, reference["artifacts"][0]["path"]))
            if ref["run_id"] == archive.run_id:
                by_call[call] = ref["evaluation_id"]
        evaluation = local.get(by_call.get(call))
        if not evaluation or not evaluation.get("complete") or not evaluation.get("planned"):
            continue
        if evaluation.get("not_started") or evaluation.get("cancelled"):
            continue
        result.append(dict(
            attempt_id=attempt,
            evaluation_id=evaluation["evaluation_id"],
            source_run_id=archive.run_id,
            valid=evaluation["valid"],
        ))
    return result


def read_report(directory):
    from corsi.kernel.state.run import validate
    from corsi.report.usage import explain

    archive = open_committed_archive(directory)
    directory, run_id = archive.directory, archive.run_id
    rows = archive.history()
    runtime = {}
    report_keys = {
        "recipe:identity",
        "recipe:prepared",
        "recipe:root",
        "recipe:cost-policy",
        "run",
        "run:finished",
        "run:mode",
        "branch:import",
    }
    for row in rows:
        event = row["event"]
        key = event.get("metadata", {}).get("key")
        eligible = event["kind"] == "runtime_recorded" and isinstance(key, str)
        if eligible and (key in report_keys or key.startswith(("manual-evaluation:", "hotfix:round:"))):
            reference = event["artifacts"][0]
            runtime[key] = json.loads(read_regular(directory, reference["path"]))
    identity = runtime.get("recipe:identity")
    if identity is None:
        raise ValueError("No committed Recipe identity")
    validate(directory, identity)
    prepared = committed_prepared(archive)
    benchmark = prepared_declaration(prepared, identity)
    task_counts = None if prepared is None else dict(Counter(task["split"] for task in prepared["tasks"]))
    final = runtime.get("run:finished")
    state = (
        "stopped"
        if final is not None
        else ("started" if "run" in runtime else "prepared" if "recipe:prepared" in runtime else "preparing")
    )
    budget = dict(identity["config"]["loop"]["budget"])
    hotfix_rounds = []
    hotfix_revisions = {}
    for key, value in runtime.items():
        if key.startswith("hotfix:round:") and value["requests"]:
            hotfix_rounds.append(dict(key=key, revisions=[r["revision"] for r in value["requests"]]))
            for request in value["requests"]:
                budget.update(request["changes"].get("budget", {}))
                hotfix_revisions[request["revision"]] = request
    meter = UsageMeter(
        run_id,
        lambda _: None,
        price_file=directory / "preparation/prices.yaml",
        currency=budget["currency"],
        cost_basis=budget["cost_basis"],
        token_limit=budget.get("token_limit"),
        cost_limit=budget.get("cost_limit"),
        **runtime.get("recipe:cost-policy", {}),
    )
    usage_facts = UsageRecorder(archive).facts()
    meter.restore(usage_facts)
    usage = meter.summary()
    flow = identity["config"].get("orchestrator", {})
    evaluations = []
    for row in archive.query(kind="evaluation_recorded"):
        event = row["event"]
        report = _evaluation_report(directory, event)
        if event.get("metadata", {}).get("invocation") != "manual" and (
            event["evaluation_id"].endswith(":showcase")
            and any(task_id.endswith("@showcase") for task_id in event["conditions"]["task_ids"])
        ):
            continue  # Legacy managed showcases were indexed as Train evaluations.
        report_fields = (
            "complete",
            "coverage",
            "planned",
            "valid",
            "failure_scored",
            "warning",
            "errors",
            "cancelled",
            "not_started",
            "denominator",
            "conditions",
        )
        details = {key: report.get(key) for key in report_fields} if report else dict(event.get("metadata", {}))
        if report and _task_execution_failures_only(report):
            details["task_execution_failures_only"] = True
            binary = binary_score(report)
            if binary:
                details["binary_score"] = binary
        invocation = details.pop("invocation", event.get("metadata", {}).get("invocation", "kernel"))
        evaluations.append(
            dict(
                evaluation_id=event["evaluation_id"],
                snapshot_id=event["snapshot"]["snapshot_id"],
                split=event["purpose"],
                invocation=invocation,
                started_at=event.get("occurred_at"),
                recorded_at=event.get("observed_at"),
                metrics=event["metrics"],
                formatted_metrics=formatted_scores(report, details=True),
                failures=[
                    dict(
                        task_id=item["task_id"],
                        repetition=item["repetition"],
                        status=item["status"],
                        stage=item.get("failed_stage"),
                        retries=item.get("retries", 0),
                        cause=_failure_cause(item, report["conditions"]),
                    )
                    for item in (report or {}).get("items", [])
                    if item["status"] != "graded"
                ],
                **details,
            )
        )
    recorded_ids = {evaluation["evaluation_id"] for evaluation in evaluations}
    for key, request in runtime.items():
        if key.startswith("manual-evaluation:") and request["evaluation_id"] not in recorded_ids:
            evaluations.append(dict(request, invocation="manual", status="pending", metrics=None))
    branch = runtime.get("branch:import") or {}
    call_artifacts = {}
    for row in rows:
        event = row["event"]
        if event["kind"] == "call_result" and len(event["artifacts"]) > 1:
            call_artifacts[event["call_id"]] = event["artifacts"][1:]
        elif event["kind"] == "runtime_recorded" and event.get("artifacts"):
            cid = event.get("metadata", {}).get("call_id")
            if isinstance(cid, str) and cid:
                call_artifacts.setdefault(cid, list(event["artifacts"]))
    from corsi.kernel.state.candidates import CandidateTree
    from corsi.kernel.state.versions import version_state

    evidence = final.get("selected_evaluation") if final else None
    selected_record = archive.evaluation(evidence["evaluation_id"]) if evidence else None
    selected_event = selected_record["event"] if selected_record else None
    train_search = selected_event["purpose"] == "train" if selected_event else flow.get("use") == "opro"
    tree = CandidateTree(archive).summary(
        primary_metric=benchmark.get("primary_metric"),
        eligible_ids=final["versions"]
        if final and (train_search or "selected_search" in final)
        else version_state(archive)["population"],
        score_split="train" if train_search else "val",
        score_conditions=selected_event["conditions"]["task_set_id"] if selected_event else None,
        selected_evaluation=selected_event["evaluation_id"] if selected_event else None,
    )
    recipe_summary = dict(
        name=identity["config"].get("name"),
        max_attempts=identity["config"]["loop"].get("max_attempts", 0),
        orchestrator=orchestrator_display_name(flow),
        grader=(prepared or {}).get("conditions", {}).get("grader_id"),
    )
    if flow.get("module") and flow.get("normal_endings"):
        recipe_summary["orchestrator_normal_endings"] = list(flow["normal_endings"])
    return dict(
        run_id=run_id,
        evolution_tree=tree,
        operators=flow.get("operators", identity["config"].get("operators", {})),
        fixed_operator_stages=identity.get("fixed_operator_stages", []),
        call_artifacts=call_artifacts,
        status=state,
        reason=final["reason"] if final else None,
        mode=runtime.get("run:mode", "evolution"),
        sequence=rows[-1]["sequence"] if rows else 0,
        complete_read=archive.tail_offset is None,
        warning=None
        if archive.tail_offset is None
        else (f"Incomplete archive tail at byte {archive.tail_offset}; showing complete prefix"),
        root_id=runtime.get("recipe:root", {}).get("root_id"),
        recipe=recipe_summary,
        selected_version=final.get("selected_version") if final else None,
        **{key: final[key] for key in ("selected_evaluation", "selected_search") if final and key in final},
        versions=[r["event"]["snapshot"] for r in archive.query(kind="snapshot_recorded")],
        accepted_versions=archive.accepted_versions(),
        attempts=[
            dict(attempt_id=r["event"]["attempt_id"], **archive.attempt(r["event"]["attempt_id"]))
            for r in archive.query(kind="attempt_started")
        ],
        benchmark=benchmark,
        task_counts=task_counts,
        evaluations=evaluations,
        train_batches=_train_batches(archive, rows, evaluations),
        **(
            {
                "branch": {
                    key: branch[key] for key in ("branched_from", "start_round") if key in branch
                }
            }
            if branch
            else {}
        ),
        usage=usage,
        usage_context=explain(usage, usage_facts, benchmark.get("grading_metering")),
        **(
            {"hotfix_rounds": hotfix_rounds, "hotfix_revisions": list(hotfix_revisions.values())}
            if hotfix_rounds
            else {}
        ),
        **({"search": final["search"]} if final and "search" in final else {}),
    )
