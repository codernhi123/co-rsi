"""Read committed progress; spectator/Test data never enters diagnosis feedback."""

import hashlib
import json
import math
from pathlib import Path

from corsi.application import hotfix
from corsi.contracts.recipe import orchestrator_key
from corsi.kernel.checkpoint.catalog import candidates, committed, open_source
from corsi.report import records
from corsi.substrate.process.pythonpath import WorkspaceImportScope, active_pythonpath_override
from corsi.substrate.storage._archive_storage import artifact_digest, read_regular


def _observation_pythonpath(effective):
    override = active_pythonpath_override()
    if override:
        return override
    paths = effective.get("pythonpath") or ()
    return tuple(str(path) for path in paths if path and Path(path).is_dir())


def failure_events(history):
    # Only optimization-stage terminals feed repair; Test grading is never tuning feedback.
    result = []
    for row in history:
        event = row["event"]
        if event["kind"] not in {"stage_result", "attempt_finished"}:
            continue
        if event.get("purpose") == "test":
            continue
        if event.get("status") in {"failed", "error", "timeout"}:
            result.append(event)
    return result


def failure_revisions(failures, rounds, pins):
    """Map each failure to its own round's frozen configuration, never wall time."""
    result = {}
    for failure in failures:
        matched = set()
        for row in rounds:
            if any(b["attempt_id"] == failure.get("attempt_id") for b in row["branches"]):
                matched.add(row["round"])
        configurations = []
        for pin in pins:
            index = pin["key"].rsplit(":", 1)[-1]
            if index.isdigit() and int(index) + 1 in matched:
                configurations.append(pin["revisions"])
        result[failure["record_id"]] = configurations[0] if len(configurations) == 1 else None
    return result


def finite_score(value):
    return type(value) in (int, float) and math.isfinite(value)


def metric_key(metrics, metric):
    """Resolve an exact metric or a unique role-qualified spelling; never pick a role arbitrarily."""
    if metric in metrics:
        return metric
    matches = []
    if "." not in metric:
        matches = [key for key in metrics if key.endswith("." + metric)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous metric {metric}; specify role.metric")
    if metrics:
        raise ValueError(f"Unknown observation metric: {metric}")
    return None


def curve_scores(curves, metric):
    matches = [curve for curve in curves if f"{curve['id']}.{curve['metric']}" == metric]
    if not matches:
        matches = [curve for curve in curves if curve["metric"] == metric]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous metric {metric}; specify role.metric")
    if not matches:
        raise ValueError(f"Unknown observation metric: {metric}")
    scores = []
    for point in matches[0]["points"]:
        if finite_score(point.get("score")):
            scores.append(dict(round=point["round"], score=point["score"]))
    return scores


def project_scores(view, archive, effective, metric, completed):
    curves = view.get("group_series", [])
    if curves:
        return curve_scores(curves, metric)
    with WorkspaceImportScope(_observation_pythonpath(effective)):
        points = candidates(archive, orchestrator_key(effective["orchestrator"]), allow_fallback=True)
    baseline = next((e for e in view.get("evaluations", []) if e["evaluation_id"] == "baseline"), {})
    metrics = baseline.get("metrics", {})
    retained = metrics.get(metric_key(metrics, metric))
    scores = []
    if finite_score(retained):
        scores.append(dict(round=0, score=retained))
    for row in completed:
        members = [value for value in points.values() if value.get("round") == row["round"]]
        # Parallel branching requires its own retained-population score projection.
        if len(members) != 1:
            break
        node = members[0]
        if node["status"] == "promoted":
            metrics = node.get("scores", {}).get("val", {})
            retained = metrics.get(metric_key(metrics, metric))
        if finite_score(retained):
            scores.append(dict(round=row["round"], score=retained))
    return scores


def successful_rounds(completed):
    result = []
    failures = {"failed", "error", "timeout", "cancelled"}
    for row in completed:
        for branch in row["branches"]:
            if branch.get("finished") and branch.get("status") not in failures:
                result.append(row["round"])
                break
    return result


def prompt_evidence(directory, archive, store, history, view, effective):
    binding = effective["orchestrator"]["operators"]["optimize"]
    if (binding.get("module"), binding.get("name")) != (
        "corsi.orchestration.operator.optimize.meta_prompt_repair",
        "MetaPromptRepair",
    ):
        return {}
    from corsi.orchestration.operator.optimize.meta_prompt_repair import PATH

    baseline = next((e for e in view.get("evaluations", []) if e["evaluation_id"] == "baseline"), None)
    if baseline is None:
        return {}
    with WorkspaceImportScope(_observation_pythonpath(effective)):
        nodes = candidates(archive, orchestrator_key(effective["orchestrator"]), allow_fallback=True)
    completed = {r["round"] for r in view.get("round_progress", {}).get("rounds", []) if r["committed"]}
    retained = [n for n in nodes.values() if n["status"] == "promoted" and n.get("round") in completed]
    snapshot = retained[-1]["snapshot_id"] if retained else baseline["snapshot_id"]
    raw = store.load(snapshot).files[PATH].content
    if len(raw) > 12000:
        raise ValueError("Prompt exceeds diagnostic input bound")
    feedback = []
    for row in reversed(history):
        event = row["event"]
        if event["kind"] != "evaluation_recorded" or event.get("purpose") != "train":
            continue
        for ref in event.get("artifacts", []):
            if not ref["path"].startswith("evaluations/") or not ref["path"].endswith(".json"):
                continue
            if artifact_digest(directory, ref["path"]) != ref["sha256"]:
                raise ValueError("Train feedback digest mismatch")
            value = json.loads(read_regular(directory, ref["path"]))
            if not isinstance(value, dict):
                continue
            report = value.get("report", {})
            if value.get("kind") != "report" or report.get("split") != "train":
                continue
            # Evaluation conditions contain (id, content digest), not public inputs.
            # Read the committed preparation and select Train before constructing evidence.
            tasks = {t["task_id"]: t for t in committed(archive, "recipe:benchmark")["tasks"] if t["split"] == "train"}
            membership = dict(report["conditions"]["tasks"])
            for item in report.get("items", [])[:2]:
                task = tasks.get(item["task_id"])
                if task is None or task["content_id"] != membership.get(item["task_id"]):
                    raise ValueError("Train feedback task identity mismatch")
                output = next(
                    (
                        c["result"].get("output", {})
                        for c in item.get("calls", [])
                        if c.get("stage") == "execute" and isinstance(c.get("result"), dict)
                    ),
                    {},
                )
                prompt = task["public_input"].get("prompt", "")
                feedback.append(
                    dict(
                        task_id=item["task_id"],
                        input=prompt[:2000] + prompt[-2000:],
                        answer=str(output.get("answer", ""))[:600],
                        scores=item.get("scores", {}),
                    )
                )
        if feedback:
            break
    return dict(
        prompt=dict(
            path=PATH, snapshot_id=snapshot, sha256=hashlib.sha256(raw).hexdigest(), content=raw.decode("utf-8")
        ),
        train_feedback=feedback,
    )


def observe(directory, metric, now):
    directory, identity = hotfix.locate(directory)
    archive, store, _ = open_source(directory)
    history = list(archive.history())
    control = hotfix.inspect(directory)
    revisions = control["revisions"]
    effective = hotfix.configuration(directory, revisions=revisions)
    progress = []
    progress_kinds = {"stage_result", "attempt_finished", "evaluation_recorded", "version_promoted"}
    for row in history:
        event = row["event"]
        if event["kind"] in progress_kinds and event.get("purpose") != "test":
            progress.append(row)
    failure_rows = failure_events(history)
    failures = [event["record_id"] for event in failure_rows]
    deadlines, unknown = [], False
    for request in (directory / "executions").glob("*/request.json"):
        if (request.parent / "finished.json").is_file():
            continue
        value = json.loads(read_regular(request.parent, request.name))
        deadline = value.get("deadline")
        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            unknown = True
        else:
            deadlines.append(deadline)
    view = records.summary(directory)
    completed = [r for r in view.get("round_progress", {}).get("rounds", []) if r["committed"]]
    all_rounds = view.get("round_progress", {}).get("rounds", [])
    scores = project_scores(view, archive, effective, metric, completed)
    valid_rounds = {0, *(r["round"] for r in completed)}
    scores = [p for p in scores if p["round"] in valid_rounds]
    details = []
    detail_fields = ("record_id", "stage", "status", "reason", "failure_kind")
    for event in failure_rows[-20:]:
        details.append({key: event.get(key) for key in detail_fields})
    return dict(
        run_id=identity["run_id"],
        effective=effective,
        revision=len(revisions),
        **prompt_evidence(directory, archive, store, history, view, effective),
        requests=revisions,
        pins=control["rounds"],
        cursor=progress[-1]["sequence"] if progress else 0,
        failures=failures,
        failure_details=details,
        rounds=[r["round"] for r in completed],
        scores=scores,
        failure_revisions=failure_revisions(failure_rows, all_rounds, control["rounds"]),
        successful_rounds=successful_rounds(completed),
        active=any(t > now for t in deadlines),
        overdue=any(t <= now for t in deadlines),
        uncertain=unknown or bool(view.get("error")),
        terminal=archive.get("runtime:run:finished") is not None,
    )
