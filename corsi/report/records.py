# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read committed framework records without importing or mutating the framework.

Lab is a management consumer. Archive references decide results and metering;
best-effort observations only add execution context.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
from collections import Counter, deque
from copy import deepcopy
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import Any


def artifact(run_dir: Path, reference: dict) -> Any:
    relative = Path(reference["path"])
    path = run_dir / relative
    if relative.is_absolute() or ".." in relative.parts or not path.resolve().is_relative_to(run_dir.resolve()):
        raise ValueError("Artifact outside run directory")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != reference["sha256"]:
        raise ValueError(f"Artifact digest mismatch: {relative}")
    return json.loads(data)


def decode_event(line: str | bytes, *, stream: str = "archive") -> dict[str, Any]:
    """Decode an event object from one record, raising ValueError on malformed data."""
    record = json.loads(line)
    if not isinstance(record, dict):
        raise ValueError("Expected a record object")
    event = record.get("event") if stream == "archive" else record
    if not isinstance(event, dict):
        raise ValueError("Expected an event object")
    metadata = event.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        raise ValueError("Expected event metadata to be an object")
    attempt_id = event.get("attempt_id")
    if attempt_id is not None and not isinstance(attempt_id, str):
        raise ValueError("Expected event attempt_id to be a string")
    references = event.get("artifacts")
    if references is not None and (
        not isinstance(references, list)
        or any(
            not isinstance(ref, dict) or not isinstance(ref.get("path"), str) or not isinstance(ref.get("sha256"), str)
            for ref in references
        )
    ):
        raise ValueError("Expected event artifacts to contain path and digest references")
    return event


def _event_identity(event: dict[str, Any]) -> tuple[str, str]:
    run_id = event.get("run_id")
    record_id = event.get("record_id")
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("Expected a nonempty run_id")
    if not isinstance(record_id, str) or not record_id.strip():
        raise ValueError("Expected a nonempty record_id")
    return run_id, record_id


def page(run_dir: Path, *, stream="archive", cursor=None, limit=200, call_id=None, execution_id=None):
    """Bound scans as well as output; advance even when filters match no events."""
    if stream not in ("archive", "observations"):
        raise ValueError("Unknown event stream")
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("Event limit must be between 1 and 1000")
    paths = (
        [run_dir / "archive.jsonl"]
        if stream == "archive"
        else sorted((run_dir / "observability").glob("events-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9].jsonl"))
    )
    run_id = _run_id(run_dir)
    cursor = cursor or dict(run_id=run_id, stream=stream, file=paths[0].name if paths else None, offset=0)
    if cursor.get("run_id") != run_id or cursor.get("stream") != stream:
        raise ValueError("Cursor belongs to another run or stream")
    offset = cursor.get("offset", 0)
    if type(offset) is not int or offset < 0:
        raise ValueError("Invalid event offset")
    names = [p.name for p in paths]
    gap = bool(cursor.get("file") and cursor["file"] not in names)
    index = names.index(cursor["file"]) if cursor.get("file") in names else 0
    if gap:
        offset = 0
    page_events, scanned = [], 0
    end = dict(cursor)
    seen = set()
    while index < len(paths):
        path = paths[index]
        try:
            with path.open("rb") as handle:
                if offset > path.stat().st_size:
                    gap, offset = True, 0
                handle.seek(offset)
                while scanned < limit:
                    start = handle.tell()
                    line = handle.readline()
                    if not line:
                        break
                    if not line.endswith(b"\n"):
                        # Do not acknowledge a writer's partial record.
                        return dict(
                            events=page_events,
                            cursor=dict(run_id=run_id, stream=stream, file=path.name, offset=start),
                            has_more=False,
                            gap=True,
                        )
                    scanned += 1
                    end = dict(run_id=run_id, stream=stream, file=path.name, offset=handle.tell())
                    try:
                        event = decode_event(line, stream=stream)
                        event_run_id, identity = _event_identity(event)
                    except ValueError:
                        gap = True
                        continue
                    if event_run_id != run_id or identity in seen:
                        continue
                    seen.add(identity)
                    if call_id is not None and event.get("call_id") != call_id:
                        continue
                    if execution_id is not None and event.get("execution_id") != execution_id:
                        continue
                    page_events.append(event)
                if scanned >= limit:
                    more = handle.tell() < path.stat().st_size or index + 1 < len(paths)
                    return dict(events=page_events, cursor=end, has_more=more, gap=gap)
        except FileNotFoundError:
            gap = True
        index, offset = index + 1, 0
    return dict(events=page_events, cursor=end, has_more=False, gap=gap)


def _run_id(run_dir: Path) -> str | None:
    try:
        with (run_dir / "archive.jsonl").open("rb") as handle:
            for line in handle:
                if not line.endswith(b"\n"):
                    break
                try:
                    run_id, _ = _event_identity(decode_event(line))
                except ValueError:
                    # A corrupt prefix cannot supply the run identity for future pages.
                    continue
                return run_id
    except OSError:
        return None
    return None


def events(run_dir, stream="archive", diagnostics=None):
    cursor = None
    while True:
        result = page(run_dir, stream=stream, cursor=cursor, limit=1000)
        if result["gap"] and diagnostics is not None:
            diagnostics.append(f"{stream}: incomplete, expired or unreadable event bytes")
        yield from result["events"]
        if not result["has_more"]:
            return
        cursor = result["cursor"]


def token_summary(usage):
    """One display contract for detail/comparison; unknown usage is never zero."""
    reported = usage.get("reported_tokens")
    if type(reported) in (int, float) and math.isfinite(reported) and reported >= 0:
        return dict(
            tokens=reported,
            complete=bool(usage.get("reported_complete")),
            source=usage.get("reported_source", "reported"),
        )
    known = usage.get("known_tokens", 0)
    complete = bool(usage.get("complete"))
    tokens = known if known or complete or usage.get("known_token_records") else None
    return dict(tokens=tokens, complete=complete, source="framework")


def _evaluation(event):
    metadata = event.get("metadata") or {}
    return dict(
        evaluation_id=event.get("evaluation_id"),
        snapshot_id=(event.get("snapshot") or {}).get("snapshot_id"),
        split=event.get("purpose"),
        metrics=event.get("metrics") or {},
        complete=metadata.get("complete"),
        coverage=metadata.get("coverage"),
        attempt_id=event.get("attempt_id"),
        call_id=event.get("call_id"),
        execution_id=event.get("execution_id"),
        at=event.get("occurred_at"),
        recorded_at=event.get("observed_at"),
        is_probe=event.get("purpose") == "train" and ":probe:" in str(event.get("evaluation_id")),
        is_showcase=str(event.get("evaluation_id", "")).endswith(":showcase"),
        invocation=metadata.get("invocation"),
    )


class _UsageProjection:
    def __init__(self, run_dir):
        self.run_dir = run_dir
        self.seen = set()
        self.native = {}
        self.usage = dict(
            known_tokens=0,
            known_token_records=0,
            incomplete_usage=0,
            calls=0,
            unknown_call_counts=0,
            unmetered=0,
            models={},
            files=0,
            complete=True,
            errors=[],
        )

    def observe(self, event):
        kind = event.get("kind")
        usage = self.usage
        native_usage = self.native
        usage_seen = self.seen
        if kind == "runtime_recorded" and (event.get("metadata") or {}).get("execution_id"):
            for reference in event.get("artifacts") or []:
                if reference.get("path", "").endswith("/native-usage.json"):
                    try:
                        value = artifact(self.run_dir, reference)
                        native_usage[(value["native_session_id"], value["sequence"])] = value
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        usage["errors"].append(str(exc))
        elif kind == "usage_recorded":
            for reference in event.get("artifacts") or []:
                try:
                    fact = artifact(self.run_dir, reference)
                    if not isinstance(fact, dict) or not isinstance(fact.get("context"), dict):
                        raise ValueError("Usage artifact must contain a context object")
                    identity = (fact["context"]["run_id"], fact["call_id"])
                    if any(not isinstance(value, str) or not value for value in identity):
                        raise ValueError("Usage artifact requires a run ID and call ID")
                    if identity in usage_seen:
                        continue
                    metered = fact.get("usage", {})
                    if not isinstance(metered, dict):
                        raise ValueError("Usage artifact must contain a usage object")
                    count = metered.get("known_tokens")
                    if count is not None and (type(count) is not int or count < 0):
                        raise ValueError("Usage known_tokens must be a nonnegative integer")
                    call_count = fact.get("call_count")
                    if call_count is not None and (type(call_count) is not int or call_count < 0):
                        raise ValueError("Usage call_count must be a nonnegative integer")
                    usage_seen.add(identity)
                    usage["files"] += 1
                    usage["known_tokens"] += count or 0
                    if metered.get("known_tokens") is not None and (
                        fact.get("metering") != "none" and metered.get("complete") is True
                    ):
                        usage["known_token_records"] += 1
                    usage["incomplete_usage"] += metered.get("complete") is not True
                    usage["unmetered"] += fact.get("metering") == "none"
                    usage["calls"] += call_count or 0
                    usage["unknown_call_counts"] += call_count is None
                    if fact.get("model"):
                        usage["models"][fact["model"]] = usage["models"].get(fact["model"], 0) + 1
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    usage["errors"].append(str(exc))

    def finish(self, run_id):
        usage = self.usage
        native_usage = self.native
        usage["complete"] = bool(usage["files"]) and not any(
            (
                usage["incomplete_usage"],
                usage["unmetered"],
                usage["unknown_call_counts"],
                usage["errors"],
            )
        )
        recovered = self.run_dir / "logs/native-usage.json"
        if recovered.is_file():
            try:
                extra = json.loads(recovered.read_bytes())
                if not isinstance(extra, dict):
                    raise ValueError("Native usage supplement must be a JSON object")
                if extra.get("run_id") == run_id:
                    sessions = extra.get("sessions", [])
                    if not isinstance(sessions, list) or any(
                        not isinstance(value, dict) or not isinstance(value.get("native_session_id"), str)
                        for value in sessions
                    ):
                        raise ValueError("Native usage sessions must contain session objects")
                    for value in sessions:
                        sid = value["native_session_id"]
                        native_usage = {key: item for key, item in native_usage.items() if key[0] != sid}
                        native_usage[(sid, "session_total")] = value
            except (OSError, ValueError, KeyError, TypeError) as exc:
                usage["errors"].append(str(exc))
        if native_usage:
            values = list(native_usage.values())
            valid = []
            counters = ("input_tokens", "output_tokens", "total_tokens", "calls")
            for value in values:
                if not all(type(value.get(key)) is int and value[key] >= 0 for key in counters):
                    continue
                if value["total_tokens"] == value["input_tokens"] + value["output_tokens"]:
                    valid.append(value)
            usage["native"] = dict(
                input_tokens=sum(v["input_tokens"] for v in valid),
                output_tokens=sum(v["output_tokens"] for v in valid),
                total_tokens=sum(v["total_tokens"] for v in valid),
                calls=sum(v["calls"] for v in valid),
                sessions=len({key[0] for key in native_usage}),
                complete=len(valid) == len(values) and all(v.get("complete") is True for v in valid),
                source="jiuwenswarm.native_usage",
            )
            usage["native"]["missing_usage_calls"] = sum(
                value.get("missing_usage_calls", 0)
                for value in valid
                if type(value.get("missing_usage_calls", 0)) is int
            )
            if valid:
                agentic = any(value.get("source") == "agentic_session_sqlite" for value in valid)
                usage["reported_tokens"] = usage["native"]["total_tokens"] + (usage["known_tokens"] if agentic else 0)
                usage["reported_complete"] = usage["complete"] and usage["native"]["complete"]
                usage["reported_source"] = "framework_and_native_agent_sessions" if agentic else "native_sessions"
        usage["summary"] = token_summary(usage)
        return usage


def retained_evaluations(evaluations, snapshot=None):
    """Read complete, full-coverage scores for a retained snapshot; exclude probes and showcases."""
    selected = []
    for evaluation in evaluations:
        if evaluation.get("complete") is not True or evaluation.get("coverage") not in (None, 1):
            continue
        if evaluation.get("is_probe") or evaluation.get("is_showcase"):
            continue
        if snapshot is not None and evaluation.get("snapshot_id") != snapshot:
            continue
        selected.append(evaluation)
    return selected


def overview(run_dir):
    """Read list fields from the committed event stream without loading call artifacts."""
    try:
        archive_stat = (run_dir / "archive.jsonl").stat()
    except OSError:
        return dict(status="no_log", attempts=0, evaluations=[], run_id=None, result=None)
    index, results, metering, errors = _overview_index(run_dir, archive_stat.st_mtime_ns, archive_stat.st_size)
    errors = list(errors)
    result = None
    for reference in results:
        try:
            value = artifact(run_dir, reference)
            if not isinstance(value, dict):
                raise ValueError("Formal run result must be a JSON object")
            result = value
        except (OSError, ValueError, KeyError, TypeError) as exc:
            errors.append(str(exc))
    selections = []
    for entry in index.get("selection_events", []):
        if entry.get("reference"):
            try:
                value = artifact(run_dir, entry["reference"])
                if not isinstance(value, dict):
                    raise ValueError("Retained selection must be a JSON object")
                snapshot = value.get("selected") or value.get("snapshot_id")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                errors.append(f"Retained selection: {exc}")
                continue
        else:
            snapshot = entry.get("snapshot_id")
        if snapshot:
            selections.append(
                dict(
                    snapshot_id=snapshot, evaluation_id=entry.get("evaluation_id"), initial=entry.get("initial", False)
                )
            )
    retained_selections = [entry for entry in selections if not entry["initial"]]
    selected = (result or {}).get("selected_version") or (
        retained_selections[-1]["snapshot_id"] if retained_selections else None
    )
    eligible = retained_evaluations(index["evaluations"])
    retained = [e for e in eligible if e.get("snapshot_id") == selected] if selected else eligible
    history = []
    for entry in selections:
        candidates = []
        for evaluation in eligible:
            if evaluation.get("snapshot_id") == entry["snapshot_id"] and evaluation.get("split") == "val":
                candidates.append(evaluation)
        preferred = next((e for e in candidates if e["evaluation_id"] == entry.get("evaluation_id")), None)
        value = preferred or next(reversed(candidates), None)
        if value:
            history.append(value)
    meter = _UsageProjection(run_dir)
    for event in metering:
        meter.observe(event)
    return dict(
        index,
        selected_version=selected,
        retained_evaluations=retained,
        retained_history=history or (eligible if not selected else []),
        status="completed" if result is not None else "unknown",
        result=result,
        usage=meter.finish(index["run_id"]),
        error="; ".join(errors) or None,
    )


def _attempt_round_number(key, explicit, evolution_round, fallback):
    """Explicit rounds are one-based, numeric evolution indices are zero-based."""
    if type(explicit) is int and explicit > 0:
        return explicit
    if type(evolution_round) is int and evolution_round >= 0:
        return evolution_round + 1
    match = re.match(r"attempt-(\d+)(?:-|$)", str(key))
    return int(match[1]) + 1 if match else fallback


@lru_cache(maxsize=512)
def _overview_index(run_dir, modified_ns, size):
    # Cache the archive scan. Referenced bytes may change independently and
    # must pass the same integrity checks on every list/detail observation.
    attempts, evaluations, seen = set(), [], set()
    results, metering, errors = [], [], []
    updated, latest = None, None
    root_selection, promotions, commits = [], [], []
    round_numbers = set()
    parallel = False
    for event in events(run_dir, diagnostics=errors):
        identity = event.get("record_id")
        if identity in seen:
            continue
        seen.add(identity)
        timestamp = event.get("observed_at") or event.get("occurred_at")
        if isinstance(timestamp, str):
            try:
                instant = datetime.fromisoformat(timestamp)
                if instant.tzinfo is not None and (latest is None or instant > latest):
                    updated, latest = timestamp, instant
            except ValueError:
                pass
        kind = event.get("kind")
        metadata = event.get("metadata") or {}
        runtime_key = metadata.get("key")
        round_commit = isinstance(runtime_key, str) and (
            runtime_key.endswith("-group:finished")
            or runtime_key.startswith("evolution-round:")
            and runtime_key.endswith(":commit")
        )
        if kind == "attempt_started":
            attempts.add(event.get("attempt_id"))
            number = _attempt_round_number(
                event.get("attempt_id"), metadata.get("round"), metadata.get("evolution_round"), None
            )
            if number is not None:
                round_numbers.add(number)
            branch = re.fullmatch(r"attempt-\d+-(?:agent|branch)-.+", str(event.get("attempt_id")))
            parallel = parallel or bool(branch)
        elif kind == "snapshot_recorded" and not root_selection:
            root_selection.append(
                dict(
                    snapshot_id=(event.get("snapshot") or {}).get("snapshot_id"), evaluation_id="baseline", initial=True
                )
            )
        elif kind == "version_promoted":
            promotions.append(dict(snapshot_id=(event.get("snapshot") or {}).get("snapshot_id")))
        elif kind == "runtime_recorded" and round_commit:
            references = event.get("artifacts") or []
            if references:
                match = re.fullmatch(r"attempt-(\d+)-group:finished", metadata["key"])
                commits.append(
                    dict(
                        reference=references[0],
                        evaluation_id=(f"attempt-{int(match[1]) + 1}-group:baseline" if match else None),
                    )
                )
            parallel = True
        elif kind == "evaluation_recorded":
            evaluations.append(_evaluation(event))
        elif kind == "runtime_recorded" and metadata.get("key") == "run:finished":
            references = event.get("artifacts") or []
            if references:
                results.append(references[0])
            else:
                errors.append("run:finished has no artifact reference")
        native_runtime = kind == "runtime_recorded" and metadata.get("execution_id")
        if kind == "usage_recorded" or (
            native_runtime
            and any(ref.get("path", "").endswith("/native-usage.json") for ref in event.get("artifacts") or [])
        ):
            metering.append(event)
    index = dict(
        attempts=len(attempts),
        selection_events=root_selection + (commits if parallel else promotions),
        rounds_started=max(round_numbers, default=len(attempts)),
        evaluations=evaluations,
        run_id=_run_id(run_dir),
        updated_at=updated,
    )
    return index, results, metering, errors


def display_value(value):
    """Present the framework wire value as ordinary JSON, without loading classes."""
    if isinstance(value, list):
        return [display_value(item) for item in value]
    if not isinstance(value, dict):
        return value
    if "$wire_buffers" in value:
        return display_value(value["value"])
    if "$buffer" in value:
        return "Binary result"
    if "$type" in value and "fields" in value:
        return display_value(value["fields"])
    if "$map" in value:
        return {str(key): display_value(item) for key, item in value["$map"]}
    if "$tuple" in value:
        return [display_value(item) for item in value["$tuple"]]
    if "$bytes" in value:
        return "Binary result"
    return {key: display_value(item) for key, item in value.items()}


def group_series(evaluations, rounds, primary_metric=None):
    """One retained-policy point per completed round, from its paired reports."""
    reports = {row["evaluation_id"]: row for row in evaluations}
    roles = sorted({role for row in rounds for role in row.get("decisions", {})})
    baseline = reports.get("baseline")
    if not roles or not baseline:
        return []
    metric = primary_metric.split(".", 1)[1] if primary_metric and "." in primary_metric else "score"
    if not any(role + "." + metric in baseline["metrics"] for role in roles):
        metric = next(
            (key.split(".", 1)[1] for key in baseline["metrics"] if key.startswith(roles[0] + ".")),
            metric,
        )
    curves = []
    for role in roles:
        key = role + "." + metric if role + "." + metric in baseline["metrics"] else primary_metric
        points = [dict(round=0, score=baseline["metrics"].get(key), status="baseline")]
        for row in sorted(rounds, key=lambda x: x["round"]):
            index = row["round"]
            parent = reports.get("baseline" if index == 0 else f"attempt-{index}-group:baseline", {})
            candidate = reports.get(f"attempt-{index}-agent-{role}:group-val", {})
            decision = row.get("decisions", {}).get(role, {})
            retained = candidate if decision.get("status") == "promoted" else parent
            points.append(
                dict(
                    round=index + 1,
                    score=retained.get("metrics", {}).get(key),
                    candidate_score=candidate.get("metrics", {}).get(key),
                    status=decision.get("status"),
                    reason=decision.get("reason"),
                    evaluation_id=retained.get("evaluation_id"),
                )
            )
        curves.append(dict(id=role, label=role, metric=metric, points=points))
    return curves


def evolution_tree_view(attempts, runtime, evaluations, versions, primary, *, imported=None):
    """Project public ancestry without loading framework classes or private artifacts."""
    root = next((v.get("snapshot_id") for v in versions if v.get("snapshot_id")), None)
    nodes = [dict(node_id="root", snapshot_id=root, parent_node_id=None, status="root", committed=True)]
    inherited_selected, inherited_nodes = imported or (None, [])
    inherited_ids = {node["node_id"] for node in inherited_nodes}
    if inherited_nodes:
        lineage_fields = (
            "node_id",
            "snapshot_id",
            "parent_snapshot_id",
            "parent_node_id",
            "status",
            "reason",
            "direction",
            "evolution_round",
            "generation",
            "decision_evaluations",
            "search_decision",
        )
        nodes = [
            dict(
                {key: node[key] for key in lineage_fields if key in node},
                committed=True,
                evaluations=[
                    dict(evaluation, split=evaluation["purpose"])
                    for evaluation in node["evaluations"]
                    if evaluation["snapshot_id"] == node["snapshot_id"]
                ],
            )
            for node in inherited_nodes
        ]
    producers = {}
    for node in nodes:
        if node["snapshot_id"]:
            producers.setdefault(node["snapshot_id"], node["node_id"])
    commits = {k for k in runtime if k.startswith("evolution-round:") and k.endswith(":commit")}
    for attempt, row in attempts.items():
        if row.get("control"):
            continue
        parent = row.get("parent_snapshot_id")
        if not parent:
            continue
        generation = row.get("generation")
        if generation is None and row.get("run_id") and row.get("candidate_snapshot_id"):
            generation = dict(
                edit_base=dict(run_id=row["run_id"], snapshot_id=parent),
                additional_sources=[],
                reference_evaluations=[],
            )
        mutation = display_value((runtime.get(f"{attempt}:optimize") or {}).get("value")) or {}
        snapshot = row.get("candidate_snapshot_id") or mutation.get("snapshot_id")
        diagnosis = display_value((runtime.get(f"{attempt}:diagnose") or {}).get("value")) or {}
        round_id = row.get("evolution_round")
        nodes.append(
            dict(
                node_id=attempt,
                snapshot_id=snapshot,
                parent_snapshot_id=parent,
                parent_node_id=producers.get(parent),
                status=row.get("status", "running"),
                stages=row.get("stages", {}),
                reason=row.get("reason"),
                direction=diagnosis.get("summary"),
                evolution_round=round_id,
                committed=not round_id or f"evolution-round:{round_id}:commit" in commits,
                **({"generation": generation} if generation is not None else {}),
                **{name: row[name] for name in ("decision_evaluations", "search_decision") if name in row},
            )
        )
        if snapshot:
            producers.setdefault(snapshot, attempt)
    for node in nodes:
        if node["node_id"] in inherited_ids:
            continue
        if node["node_id"] == "root":
            node["evaluations"] = [
                e for e in evaluations if e.get("evaluation_id") in ("baseline", "opro:initial-train")
            ]
        else:
            node["evaluations"] = []
            for evaluation in evaluations:
                if evaluation.get("attempt_id") != node["node_id"]:
                    continue
                if not str(evaluation.get("evaluation_id", "")).endswith(":parent-val"):
                    node["evaluations"].append(evaluation)
    finished = runtime.get("run:finished") or {}
    last_commit = next((v for k, v in reversed(list(runtime.items())) if k in commits), {})
    selected = finished.get("selected_version") or last_commit.get("selected") or inherited_selected or root
    return dict(
        nodes=nodes,
        primary_metric=primary,
        selected_version=selected,
        **({"selected_search": finished["selected_search"]} if "selected_search" in finished else {}),
    )


@lru_cache(maxsize=128)
def _verify_file(path, size, modified_ns, digest):
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    if hasher.hexdigest() != digest:
        raise ValueError("Artifact digest mismatch")


def verify_file(path, digest):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing or unsafe artifact")
    file_stat = path.stat()
    _verify_file(path, file_stat.st_size, file_stat.st_mtime_ns, digest)


def round_progress(attempts, calls, runtime, config):
    """Project logical rounds and their branches, separately from operator calls.

    Group/tree attempt IDs encode the round, not an independent loop iteration.
    Shared selection/diagnosis calls belong to the round but are not branches.
    A parallel round completes only when its formal round record is committed.
    """
    flow = (config.get("orchestrator") or {}).get("use")
    parallel = flow in ("artifact_group", "tree_exploration") or any(
        re.fullmatch(r"attempt-\d+-(?:agent|branch)-.+", key) for key in attempts
    )
    options = (config.get("orchestrator") or {}).get("config") or {}
    expected = options.get("num_agents") if flow == "artifact_group" else options.get("parents_per_round")
    if not parallel:
        candidates = options.get("candidates") if flow == "memevolve" else None
        expected = candidates if type(candidates) is int and candidates > 0 else 1
    grouped, attempt_rounds = {}, {}
    for ordinal, (key, attempt) in enumerate(attempts.items()):
        number = _attempt_round_number(
            key, attempt.get("round_number"), attempt.get("evolution_round"), ordinal + 1
        ) - 1
        attempt_rounds[key] = number
        row = grouped.setdefault(number, dict(round=number + 1, branches=[], calls=[], committed=False))
        if attempt.get("control") or re.fullmatch(r"attempt-\d+-(selection|diagnosis)", key):
            continue
        suffix = re.fullmatch(r"attempt-\d+-(agent|branch)-(.+)", key)
        label = (
            suffix[2]
            if suffix and suffix[1] == "agent"
            else "分支 " + str(int(suffix[2]) + 1)
            if suffix and suffix[2].isdigit()
            else "实现 Agent"
        )
        row["branches"].append(
            dict(
                attempt_id=key,
                label=label,
                status=attempt.get("status"),
                finished=bool(attempt.get("finished_at")),
                stages=attempt.get("stages") or {},
            )
        )
    for key, value in runtime.items():
        group = re.fullmatch(r"attempt-(\d+)-group:(plan|finished)", key)
        tree = re.fullmatch(r"evolution-round:round-(\d+):commit", key)
        if group or tree:
            number = int((group or tree)[1])
            row = grouped.setdefault(number, dict(round=number + 1, branches=[], calls=[], committed=False))
            if tree or group[2] == "finished":
                row["committed"] = True
            elif isinstance(value, dict) and value.get("orders"):
                row["expected"] = len(value["orders"][0])
    for call in calls:
        attempt_id = call.get("attempt_id")
        if attempt_id not in attempt_rounds:
            attempt_id = next((key for key in attempts if str(call.get("call_id", "")).startswith(key + ":")), None)
        row = grouped.get(attempt_rounds.get(attempt_id))
        if row is not None:
            row["calls"].append(call)
    failed_states = {"failed", "error", "cancelled", "timeout"}
    for row in grouped.values():
        totals = dict(completed=0, running=0, failed=0, waiting=0)
        for branch in row["branches"]:
            own = []
            for item in row["calls"]:
                if item.get("attempt_id") == branch["attempt_id"] or str(item.get("call_id", "")).startswith(
                    branch["attempt_id"] + ":"
                ):
                    own.append(item)
            optimize = [c for c in own if c.get("stage") == "optimize"]
            terminal = next((c for c in reversed(optimize) if c.get("finished_at")), None)
            stage_status = branch["stages"].get("optimize")
            if terminal or stage_status:
                state = "failed" if (terminal or {}).get("status", stage_status) in failed_states else "completed"
            else:
                running = any(c.get("status") in ("running", "processing") for c in optimize)
                state = "running" if running else "waiting"
                if branch["finished"]:
                    state = "failed"
            branch["implementation_status"] = state
            totals[state] += 1
            active = None
            for call in reversed(own):
                if not call.get("finished_at") and call.get("status") in ("running", "processing"):
                    active = call.get("stage")
                    break
            branch["active_stage"] = active
        total = max(row.get("expected", 0), expected or 0, len(row["branches"]), 1 if not parallel else 0)
        totals["waiting"] += max(0, total - len(row["branches"]))
        row["implementation"] = dict(totals, total=total)
        row["attempt_ids"] = [c["attempt_id"] for c in row["branches"]]
        if not parallel:
            row["committed"] = len(row["branches"]) == total and all(b["finished"] for b in row["branches"])
        row["stages"] = {}
        for stage in ("select", "rollout", "diagnose", "optimize", "filter", "gate"):
            values = [c for c in row["calls"] if c.get("stage") == stage]
            row["stages"][stage] = dict(
                total=len(values),
                completed=sum(bool(c.get("finished_at")) for c in values),
                running=sum(not c.get("finished_at") and c.get("status") in ("running", "processing") for c in values),
                failed=sum(bool(c.get("finished_at")) and c.get("status") in failed_states for c in values),
            )
        del row["calls"]
    rounds = sorted(grouped.values(), key=lambda row: row.get("round"))
    return dict(
        mode="parallel" if parallel else "serial",
        rounds=rounds,
        current_round=rounds[-1]["round"] if rounds else 0,
        completed_rounds=sum(r["committed"] for r in rounds),
    )


def run_bindings(config, *, frozen=False):
    """Expose only display identifiers from the compiled Recipe, never client settings."""
    bindings = {}
    evaluation = config.get("evaluation") or {}
    benchmark = evaluation.get("benchmark") or {}
    if isinstance(benchmark, dict):
        scenario = benchmark.get("use") or benchmark.get("name")
        if isinstance(scenario, str) and scenario:
            bindings["scenario"] = scenario
    if evaluation.get("primary_metric"):
        bindings["primary_metric"] = evaluation.get("primary_metric")
    frozen = frozen or (config.get("loop") or {}).get("max_attempts") == 0 or (
        config.get("orchestrator") or {}
    ).get("use") == "evaluation"
    editable = (config.get("scope") or {}).get("editable") if isinstance(config.get("scope"), dict) else None
    if frozen:
        bindings["frozen"] = True
    elif isinstance(editable, list) and all(isinstance(item, str) and item.strip() for item in editable):
        bindings["editable"] = list(dict.fromkeys(editable))
    for role, component in (("target", "adapter"), ("worker", "client")):
        if frozen and role == "worker":
            continue
        spec = config.get(role)
        if not isinstance(spec, dict):
            continue
        nested = spec.get(component)
        nested = nested if isinstance(nested, dict) else {}
        options = nested.get("config") or {}
        backend = spec.get("backend") or (options.get("backend") if isinstance(options, dict) else None)
        name = backend or nested.get("use") or nested.get("name")
        if isinstance(name, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,39}(?:-source)?", name):
            bindings[role] = name
            if role == "target" and backend:
                bindings["backend"] = name
    return bindings


@lru_cache(maxsize=32)
def _prepared_metrics(directory, path, digest, size, modified):
    """Cache only public counts and declarations across live archive updates."""
    prepared = artifact(directory, {"path": path, "sha256": digest})
    return _benchmark_summary(prepared)


def _benchmark_summary(prepared):
    if not isinstance(prepared, dict) or prepared.get("schema_version") != 2:
        return {}
    tasks = prepared.get("tasks")
    conditions = prepared.get("conditions")
    if not isinstance(tasks, list) or not isinstance(conditions, dict):
        return {}
    counts = Counter(task["split"] for task in tasks if isinstance(task, dict))
    return dict(
        counts={split: counts[split] for split in ("train", "val", "test")},
        primary_metric=conditions.get("primary_metric"),
        metric_definitions=conditions.get("metrics") or {},
    )


def summary_runtime_key(key):
    """Only public state needed by detail overview; call inputs stay lazy."""
    return (
        key in ("run", "recipe:identity", "run:finished")
        or key.startswith("call:")
        and key.endswith((":attempt", ":terminal"))
        or key.startswith("batch:")
        and key.endswith(":plan")
        or ":execution:" in key
        or key.startswith("attempt-")
        and key.endswith((":diagnose", ":optimize"))
        or key.startswith("evolution-round:")
        and key.endswith(":commit")
        or key.endswith(("-group:plan", "-group:finished"))
    )


def summary_signature(run_dir):
    paths = [
        run_dir / "archive.jsonl",
        run_dir / "logs/native-usage.json",
        run_dir / "checkpoints/imported-candidates.json",
    ]
    paths.extend(sorted((run_dir / "executions").glob("*/artifacts/native-usage.json")))
    for directory in ("runtime", "usage", "observability"):
        paths.extend(sorted((run_dir / directory).glob("*.json*")))
    paths.extend(sorted((run_dir / "evaluations").glob("*/[0-9]*.json")))
    return tuple((str(p.relative_to(run_dir)), p.stat().st_size, p.stat().st_mtime_ns) for p in paths if p.is_file())


@lru_cache(maxsize=16)
def _cached_summary(run_dir, signature):
    return summary(run_dir, lightweight=True)


def cached_summary(run_dir):
    return deepcopy(_cached_summary(run_dir, summary_signature(run_dir)))


def summary(run_dir: Path, *, lightweight=False):
    result = dict(
        run_id=_run_id(run_dir),
        attempts={},
        attempt_order=[],
        evaluations=[],
        versions=[],
        promoted=[],
        runtime_keys=[],
        events=[],
        calls=[],
        workers=[],
        line_count=0,
        error=None,
        result=None,
        scheduling=None,
        concurrency=None,
        config_recorded=False,
    )
    calls, workers, runtime, seen = {}, {}, {}, set()
    formal_calls = set()
    meter = _UsageProjection(run_dir)
    timeline = deque(maxlen=1000)
    errors = [] if result["run_id"] else ["No committed run identity"]
    evaluation_refs = {}
    imported_tree = None

    def call(key):
        return calls.setdefault(key, dict(call_id=key, status="waiting", workers=[], events=[]))

    for event in events(run_dir, diagnostics=errors):
        identity = event.get("record_id")
        if identity in seen:
            continue
        seen.add(identity)
        result["line_count"] += 1
        view = dict(event, at=event.get("occurred_at"), split=event.get("purpose"))
        timeline.append(view)
        kind, attempt = event.get("kind"), event.get("attempt_id")
        meter.observe(event)
        if kind == "checkpoint_imported":
            origin = (event.get("metadata") or {}).get("branched_from")
            if isinstance(origin, dict) and isinstance(origin.get("checkpoint_id"), str):
                result["source_checkpoint"] = origin["checkpoint_id"]
        key = (event.get("metadata") or {}).get("key")
        if kind == "runtime_recorded" and isinstance(key, str):
            result["runtime_keys"].append(key)
            references = event.get("artifacts") or []
            if lightweight and key == "recipe:benchmark" and references:
                # Lightweight container mirrors can omit the prepared task file.
                ref = references[0]
                path = Path(ref["path"])
                if path.parent == Path("runtime") and (run_dir / path).is_file():
                    try:
                        info = (run_dir / path).stat()
                        result["benchmark_summary"] = deepcopy(
                            _prepared_metrics(run_dir, ref["path"], ref["sha256"], info.st_size, info.st_mtime_ns)
                        )
                    except (OSError, ValueError, TypeError, KeyError) as exc:
                        errors.append(f"{key}: {exc}")
                continue
            if lightweight and key.startswith("call:") and key.endswith(":identity"):
                logical = key[5:-9]
                formal_calls.add(logical)
                row = call(logical)
                row.update(stage=logical.rsplit(":", 1)[-1], details_available=True)
                continue
            if lightweight and ":start:" in key:
                logical = key.rsplit(":start:", 1)[0]
                row = call(logical)
                if not row.get("finished_at"):
                    row.update(status="running", stage=logical.rsplit(":", 1)[-1])
                continue
            if lightweight and not summary_runtime_key(key):
                continue
            try:
                value = artifact(run_dir, references[0])
            except (OSError, ValueError, KeyError, IndexError) as exc:
                errors.append(f"{key}: {exc}")
                continue
            runtime[key] = value
            if key == "recipe:benchmark":
                result["benchmark_summary"] = _benchmark_summary(value)
            if key == "run" and isinstance(value, dict) and type(value.get("deadline")) in (int, float):
                result["run_deadline"] = value["deadline"]
            if key == "run:finished":
                if isinstance(value, dict):
                    result["result"] = value
                else:
                    errors.append("Formal run result must be a JSON object")
            elif key == "recipe:identity":
                result["config_recorded"] = True
                config = value.get("config") or {}
                result["scheduling"] = (config.get("loop") or {}).get("scheduling")
                result["concurrency"] = (config.get("loop") or {}).get("concurrency")
                result["max_attempts"] = (config.get("loop") or {}).get("max_attempts")
            elif key == "run" and not result["config_recorded"]:
                config = value.get("config") or {}
                result.update(
                    config_recorded=True,
                    scheduling=config.get("scheduling"),
                    concurrency=config.get("concurrency"),
                    max_attempts=config.get("max_attempts"),
                )
            elif key.startswith("call:") and key.endswith(":identity"):
                formal_calls.add(key[5:-9])
                row = call(key[5:-9])
                row.update(stage=value.get("stage"), role=value.get("role"))
            elif key.startswith("call:") and key.endswith(":attempt"):
                call(key[5:-8])["attempt_id"] = value.get("attempt_id")
            elif key.startswith("call:") and key.endswith(":terminal"):
                call(key[5:-9]).update(
                    status=value["status"],
                    finished_at=event.get("occurred_at"),
                    reason=(value.get("error") or {}).get("reason"),
                )
                if not lightweight:
                    call(key[5:-9])["result"] = display_value(value.get("value"))
            elif key.startswith("batch:") and key.endswith(":plan"):
                formal_calls.update(value.get("keys") or [])
                for logical in value.get("keys") or []:
                    call(logical).setdefault("stage", value.get("stage"))
            elif ":start:" in key or ":execution:" in key:
                if value.get("execution_id"):
                    logical = key.rsplit(":start:", 1)[0] if ":start:" in key else key.rsplit(":execution:", 1)[0]
                    worker = workers.setdefault(
                        value["execution_id"],
                        dict(
                            execution_id=value["execution_id"],
                            call_id=logical,
                            status="unknown",
                            events=[],
                        ),
                    )
                    worker.update(started_at=value.get("started_at", worker.get("started_at")))
                    if ":execution:" in key:
                        worker.update(status=value.get("status", "unknown"), reason=value.get("reason"))
        if kind == "attempt_started":
            row = result["attempts"].setdefault(attempt, dict(attempt_id=attempt, stages={}))
            row["started_at"] = event.get("occurred_at")
            row.update(
                run_id=event.get("run_id"),
                parent_snapshot_id=(event.get("parent") or {}).get("snapshot_id"),
                control=(event.get("metadata") or {}).get("control", False),
                evolution_round=(event.get("metadata") or {}).get("evolution_round"),
                round_number=(event.get("metadata") or {}).get("round"),
            )
            if attempt not in result["attempt_order"]:
                result["attempt_order"].append(attempt)
        elif kind == "attempt_finished":
            row = result["attempts"].setdefault(attempt, dict(attempt_id=attempt, stages={}))
            row.update(
                status=event.get("status"),
                reason=event.get("reason"),
                finished_at=event.get("occurred_at"),
            )
            candidate = event.get("candidate") or {}
            if isinstance(candidate, dict) and candidate.get("snapshot_id"):
                row["candidate_snapshot_id"] = candidate["snapshot_id"]
                if row.get("parent_snapshot_id") is None:
                    row["parent_snapshot_id"] = event.get("parent", {}).get("snapshot_id")
            if "evaluation_refs" in event:
                row["decision_evaluations"] = event["evaluation_refs"]
            if "search_decision" in event:
                row["search_decision"] = event["search_decision"]
        elif kind in ("stage_result", "call_result"):
            metadata = event.get("metadata") or {}
            logical = event.get("call_id") or metadata.get("step_id") or f"{attempt}:{event.get('stage')}"
            row = call(logical)
            row.update(attempt_id=attempt, stage=event.get("stage") or metadata.get("stage"))
            if kind == "stage_result":
                row["stage_status"] = event.get("status")
            if kind == "call_result" or logical not in formal_calls:
                row.update(
                    status=event.get("status"),
                    reason=event.get("reason"),
                    finished_at=event.get("occurred_at"),
                )
            if attempt is not None:
                attempt_row = result["attempts"].setdefault(attempt, dict(attempt_id=attempt, stages={}))
                attempt_row["stages"][row["stage"]] = row["status"]
        elif kind == "checkpoint_committed":
            metadata = event.get("metadata") or {}
            number = metadata.get("completed_round")
            point = metadata.get("checkpoint_id")
            previous = result.get("latest_checkpoint") or {}
            if type(number) is int and number > previous.get("completed_round", 0) and isinstance(point, str):
                result["latest_checkpoint"] = dict(
                    source_run_id=event.get("run_id"), checkpoint_id=point, completed_round=number,
                )
        elif kind == "checkpoint_imported" and event.get("metadata", {}).get("method") in (
            "tree_exploration",
            "opro",
        ):
            try:
                nodes = artifact(run_dir, event["artifacts"][0])
                imported_tree = (event["metadata"].get("current_version"), nodes)
            except (OSError, ValueError, KeyError, IndexError) as exc:
                errors.append(f"Checkpoint lineage: {exc}")
        elif kind == "evaluation_recorded":
            result["evaluations"].append(_evaluation(event))
            evaluation_refs[event.get("evaluation_id")] = event.get("artifacts") or []
        elif kind == "snapshot_recorded":
            snapshot = (event.get("snapshot") or {}).get("snapshot_id")
            result["versions"].append(dict(snapshot_id=snapshot, at=event.get("occurred_at")))
            if attempt is not None:
                row = result["attempts"].setdefault(attempt, dict(attempt_id=attempt, stages={}))
                row["candidate_snapshot_id"] = snapshot
                if "generation" in event:
                    row["generation"] = event["generation"]
                    row["parent_snapshot_id"] = event["generation"]["edit_base"]["snapshot_id"]

        elif kind == "version_promoted":
            result["promoted"].append((event.get("snapshot") or {}).get("snapshot_id"))
    # Observations may enrich state, but can never change a committed terminal.
    formal_timeline = list(timeline)
    timeline.clear()
    observation_seen, observation_errors = set(), []
    for event in events(run_dir, "observations", observation_errors):
        identity = event.get("record_id")
        if identity in observation_seen:
            continue
        observation_seen.add(identity)
        view = dict(event, at=event.get("occurred_at"))
        timeline.append(view)
        logical, execution = event.get("call_id"), event.get("execution_id")
        if not logical and execution in workers:
            logical = workers[execution]["call_id"]
        if not logical:
            continue
        row = calls.get(logical)
        if row is not None:
            row["events"] = (row["events"] + [view])[-100:]
        if execution:
            worker = workers.setdefault(
                execution,
                dict(execution_id=execution, call_id=logical, status="unknown", events=[]),
            )
            worker["events"] = (worker["events"] + [view])[-100:]
            worker["last_event"] = event.get("kind")
            worker["updated_at"] = event.get("occurred_at")
            if worker["status"] not in ("completed", "failed", "cancelled", "timeout"):
                kind = event.get("kind")
                if kind in ("execution_queued", "execution_waiting_child"):
                    worker["status"] = "waiting"
                elif kind in (
                    "execution_dispatch",
                    "execution_started",
                    "execution_resumed",
                    "worker_ready",
                    "model_call_started",
                ):
                    worker["status"] = "running"
                elif kind in ("execution_observed", "execution_finished"):
                    worker["status"] = event.get("status") or "unknown"
    for worker in workers.values():
        row = calls.get(worker["call_id"])
        if row is None:
            continue
        row["workers"].append(worker)
        if not row.get("finished_at"):
            row["status"] = "running" if worker["status"] == "running" else row["status"]
    for row in calls.values():
        if row["status"] == "waiting" and any(w["status"] == "completed" for w in row["workers"]):
            row["status"] = "processing"
        row["evaluations"] = [e for e in result["evaluations"] if e.get("call_id") == row["call_id"]]
    usage = meter.finish(result["run_id"])
    rounds = (result.get("result") or {}).get("group_rounds") or [
        value for key, value in runtime.items() if key.endswith("-group:finished")
    ]
    config = (runtime.get("recipe:identity") or {}).get("config") or (runtime.get("run") or {}).get("config") or {}
    result["bindings"] = run_bindings(config)
    primary = (config.get("evaluation") or {}).get("primary_metric") or config.get("primary_metric")
    result["round_progress"] = round_progress(result["attempts"], list(calls.values()), runtime, config)
    result["selected_version"] = overview(run_dir).get("selected_version")
    flow = config.get("orchestrator") or {}
    try:
        from corsi.contracts.recipe import orchestrator_display_name

        result["optimization_flow"] = orchestrator_display_name(flow, default=None)
    except ImportError:
        if isinstance(flow, str):
            result["optimization_flow"] = flow
        elif isinstance(flow, dict):
            if flow.get("use") is not None:
                result["optimization_flow"] = str(flow["use"])
            elif flow.get("module") is not None:
                result["optimization_flow"] = f"{flow['module']}:{flow.get('name') or 'Orchestrator'}"
            else:
                result["optimization_flow"] = None
        else:
            result["optimization_flow"] = None
    result["evolution_tree"] = evolution_tree_view(
        result["attempts"],
        runtime,
        result["evaluations"],
        result["versions"],
        primary,
        imported=imported_tree,
    )
    result["group_series"] = group_series(result["evaluations"], rounds, primary)
    progress = evaluation_progress(run_dir, result["run_id"], references=evaluation_refs)
    progress_by_id = {row["evaluation_id"]: row for row in progress}
    for evaluation in result["evaluations"]:
        count = progress_by_id.get(evaluation["evaluation_id"])
        if count is not None:
            evaluation["progress"] = count
    result["evaluation_progress"] = progress
    result.update(
        calls=list(calls.values()),
        workers=list(workers.values()),
        events=sorted(
            formal_timeline + list(timeline),
            key=lambda e: e.get("observed_at") or e.get("at") or "",
        )[-1000:],
        usage=usage,
        observation_status=dict(warnings=observation_errors),
        error="; ".join(errors) or None,
    )
    return result


def evaluation_role(split, evaluation_id, attempt_id):
    """Describe the evaluation role when the persisted identity encodes one."""
    if split == "val":
        if evaluation_id == "baseline":
            return "initial_validation"
        if attempt_id is not None and evaluation_id == f"{attempt_id}:parent-val":
            return "parent_validation"
        if evaluation_id.startswith("attempt-") and evaluation_id.endswith("-group:baseline"):
            return "parent_validation"
        if attempt_id is not None and evaluation_id == f"{attempt_id}:candidate-val":
            return "candidate_validation"
    if split == "train" and attempt_id is not None and ":probe:" in evaluation_id:
        return "probe"
    return split


def evaluation_progress(run_dir, run_id=None, *, references=None, cache=None, history=False, recorded_times=None):
    """Read durable item counts without loading a runtime or disclosing tasks."""
    run_id = run_id or _run_id(run_dir)
    root = run_dir / "evaluations"
    if not run_id or root.is_symlink():
        return []
    committed = {}
    for identity, refs in (references or {}).items():
        if isinstance(identity, str):
            report = _committed_progress(root, run_id, identity, refs)
            if report is not None:
                if identity in (recorded_times or {}):
                    report["reported_at"] = recorded_times[identity]
                committed[identity] = report
    rows = dict(committed)
    for directory in root.glob("*"):
        try:
            metadata = directory.lstat()
            if not stat.S_ISDIR(metadata.st_mode):
                continue
            paths = sorted(
                (path for path in directory.glob("*.json") if path.stem.isascii() and path.stem.isdecimal()),
                key=lambda path: int(path.stem),
            )
            stamp = metadata.st_ino, metadata.st_mtime_ns, paths
            if cache is not None and directory in cache and cache[directory][0] == stamp:
                row = cache[directory][1]
            else:
                row = _evaluation_progress(directory, run_id, paths)
                if cache is not None:
                    cache[directory] = stamp, row
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if row is not None:
            identity = row["evaluation_id"]
            if identity in committed:
                rows.setdefault(identity, {})["updates"] = row["updates"]
            else:
                rows[identity] = dict(row)
    for row in rows.values():
        row["role"] = evaluation_role(row["split"], row["evaluation_id"], row["attempt_id"])
        if not history:
            row.pop("updates")
            row.pop("reported_at", None)
    return sorted(rows.values(), key=lambda row: (row["started_at"], row["evaluation_id"]))


def _read_evaluation_fact(path):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("Evaluation fact is not a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags, mode=0o600), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Evaluation fact is not a regular file")
        data = stream.read()
    return json.loads(data), data, info.st_mtime


def numeric_metrics(values):
    if not isinstance(values, dict):
        return {}
    metrics = {}
    for name, score in values.items():
        if not isinstance(name, str):
            continue
        if type(score) is int:
            metrics[name] = score
        elif isinstance(score, float) and math.isfinite(score):
            metrics[name] = score
    return metrics


class _EvaluationCounts:
    def __init__(self, conditions):
        self.tasks = {task[0] for task in conditions["tasks"]}
        self.repetitions = conditions["repetitions"]
        if type(self.repetitions) is not int or self.repetitions < 1:
            raise ValueError("Invalid repetition count")
        self.seen = set()
        self.graded_by_task = {}
        self.evaluated_questions = 0
        self.status = dict(graded=0, error=0, cancelled=0, not_started=0)

    def add(self, item):
        task, repetition = key = (item["task_id"], item["repetition"])
        status = item["status"]
        if task not in self.tasks or type(repetition) is not int:
            return False
        if not 0 <= repetition < self.repetitions or key in self.seen or status not in self.status:
            return False
        self.seen.add(key)
        self.status[status] += 1
        if status == "graded":
            count = self.graded_by_task.get(task, 0) + 1
            self.graded_by_task[task] = count
            self.evaluated_questions += count == self.repetitions
        return True

    def snapshot(self):
        return dict(
            evaluated_questions=self.evaluated_questions,
            valid_samples=self.status["graded"],
            failed_samples=self.status["error"],
            **self.status,
        )

    def totals(self):
        return dict(
            question_count=len(self.tasks), planned=len(self.tasks) * self.repetitions, repetitions=self.repetitions
        )


def _committed_progress(root, run_id, identity, references):
    token = hashlib.sha256(repr((run_id, identity)).encode()).hexdigest()
    directory = root / token
    if directory.is_symlink() or not directory.is_dir():
        return None
    for reference in reversed(references):
        if not isinstance(reference, dict) or not isinstance(reference.get("path"), str):
            continue
        path = Path(reference["path"])
        if path.parent != Path("evaluations") / token or path.suffix != ".json":
            continue
        if not path.stem.isascii() or not path.stem.isdecimal():
            continue
        try:
            fact, data, reported_at = _read_evaluation_fact(directory / path.name)
            if fact["kind"] != "report":
                continue
            if hashlib.sha256(data).hexdigest() != reference.get("sha256"):
                return None
            report = fact["report"]
            if report["run_id"] != run_id or report["evaluation_id"] != identity:
                return None
            expected = ("planned", "valid", "errors", "cancelled", "not_started")
            if not all(type(report.get(key)) is int and report[key] >= 0 for key in expected):
                return None
            counts = _EvaluationCounts(report["conditions"])
            if isinstance(report.get("items"), list):
                for item in report["items"]:
                    counts.add(item)
                metrics = counts.snapshot()
            else:
                # Old summaries without item identities can only recover full
                # question coverage from aggregate counts in the single-sample case.
                metrics = dict(
                    evaluated_questions=report["valid"] if counts.repetitions == 1 else None,
                    valid_samples=report["valid"],
                    failed_samples=report["errors"],
                    graded=report["valid"],
                    error=report["errors"],
                    cancelled=report["cancelled"],
                    not_started=report["not_started"],
                )
            return dict(
                evaluation_id=identity,
                attempt_id=report.get("attempt_id"),
                snapshot_id=report.get("snapshot_id"),
                split=report["split"],
                started_at=report["started_at"],
                **counts.totals(),
                **metrics,
                completed=metrics["graded"] + metrics["error"],
                metrics=numeric_metrics(report.get("metrics")),
                complete=report.get("complete"),
                coverage=report.get("coverage"),
                primary_binary=binary_score(report),
                reported=True,
                reported_at=reported_at,
                updates=[],
            )
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return None


def binary_score(report):
    conditions = report["conditions"]
    primary = conditions.get("primary_metric")
    definition = conditions.get("metrics", {}).get(primary, {})
    items = report.get("items")
    denominator = report.get("denominator")
    if definition.get("aggregation") != "mean" or definition.get("unit") != "fraction":
        return None
    if not isinstance(items, list) or type(denominator) is not int or denominator <= 0:
        return None
    scores = [(item.get("scores") or {}).get(primary) for item in items]
    known_scores = [score for score in scores if score is not None]
    if len(known_scores) != denominator or any(score not in (0, 1) for score in known_scores):
        return None
    total = sum(known_scores)
    score = numeric_metrics(report.get("metrics")).get(primary)
    return (int(total), denominator) if score is not None and math.isclose(score, total / denominator) else None


def _evaluation_progress(directory, run_id, paths):
    if directory.is_symlink() or not directory.is_dir():
        return None
    plan, _, _ = _read_evaluation_fact(directory / "0.json")
    if plan["kind"] != "plan" or plan["run_id"] != run_id:
        return None
    identity = plan["evaluation_id"]
    if not isinstance(identity, str) or type(plan["started_at"]) not in (float, int):
        return None
    if directory.name != hashlib.sha256(repr((run_id, identity)).encode()).hexdigest():
        return None
    counts = _EvaluationCounts(plan["conditions"])
    updates = []
    for sequence, path in enumerate(paths[1:], 1):
        if path.stem != str(sequence):
            break
        try:
            fact, _, modified = _read_evaluation_fact(path)
        except (OSError, ValueError):
            break
        if fact["kind"] == "report":
            break
        if fact["kind"] != "item":
            continue
        if fact["run_id"] != run_id or fact["evaluation_id"] != identity:
            break
        if counts.add(fact["item"]):
            updates.append((modified, counts.snapshot()))
    split = plan["split"]
    return dict(
        evaluation_id=identity,
        split=split,
        attempt_id=plan.get("attempt_id"),
        snapshot_id=plan.get("snapshot_id"),
        started_at=plan["started_at"],
        completed=counts.status["graded"] + counts.status["error"],
        reported=False,
        updates=updates,
        **counts.totals(),
        **counts.snapshot(),
    )


class RunContext:
    """Project committed operator and version facts into concise structured context."""

    def __init__(self, directory):
        self.directory = directory
        self.calls = {}
        self.attempts = {}
        self.scores = {}

    def _value(self, event):
        try:
            value = artifact(self.directory, event["artifacts"][0])
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return {}

    def project(self, event):
        kind = event["kind"]
        metadata = event.get("metadata") or {}
        key = metadata.get("key", "")
        if kind == "evaluation_recorded":
            self.scores[event.get("evaluation_id")] = dict(
                snapshot_id=(event.get("snapshot") or {}).get("snapshot_id"),
                split=event.get("purpose"),
                metrics=numeric_metrics(event.get("metrics")),
            )
            return event
        if kind == "runtime_recorded" and key == "run:finished":
            value = self._value(event)
            return dict(event, selected_version=value.get("selected_version"), reason=value.get("reason"))
        if kind == "runtime_recorded" and key.startswith("call:") and key.endswith(":identity"):
            call_id = key[5:-9]
            value = self._value(event)
            inputs = display_value(value.get("input"))
            inputs = inputs if isinstance(inputs, dict) else {}
            attempt = inputs.get("attempt")
            context = dict(
                self.attempts.get(attempt, {}), call_id=call_id, stage=value.get("stage"), attempt_id=attempt
            )
            for label, field in (("parent", "parent_report"), ("candidate", "child_report")):
                report = inputs.get(field)
                if isinstance(inputs.get(label), str):
                    context[label + "_snapshot_id"] = inputs[label]
                if isinstance(report, dict) and isinstance(report.get("snapshot_id"), str):
                    context[label + "_snapshot_id"] = report["snapshot_id"]
                    committed = self.scores.get(report.get("evaluation_id"), {})
                    if committed.get("snapshot_id") == report["snapshot_id"]:
                        context[label + "_metrics"] = committed["metrics"]
                        context["split"] = committed["split"]
            self.calls[call_id] = context
            return dict(event, **context)
        if kind not in ("stage_result", "call_result", "attempt_started", "attempt_finished"):
            return event
        attempt = event.get("attempt_id")
        stage = event.get("stage") or metadata.get("stage")
        call_id = event.get("call_id") or metadata.get("step_id") or f"{attempt}:{stage}"
        context = self.attempts.setdefault(attempt, {}) if attempt is not None else {}
        for label in ("parent", "candidate"):
            ref = event.get(label)
            if isinstance(ref, dict) and ref.get("snapshot_id"):
                context[label + "_snapshot_id"] = ref["snapshot_id"]
        if kind in ("stage_result", "call_result") and stage in (
            "select",
            "optimize",
            "gate",
            "filter",
        ):
            value = display_value(self._value(event).get("value"))
            if isinstance(value, dict):
                if stage == "select" and value.get("parent_id"):
                    context["parent_snapshot_id"] = value["parent_id"]
                if stage == "optimize" and value.get("snapshot_id"):
                    context["candidate_snapshot_id"] = value["snapshot_id"]
                if stage in ("filter", "gate") and isinstance(value.get("accepted"), bool):
                    status = event.get("status")
                    if status == "completed":
                        status = "accepted" if value["accepted"] else "rejected"
                    if status in ("accepted", "rejected"):
                        event = dict(event, status=status, reason=event.get("reason") or value.get("reason"))
        shared = dict(context, **{k: v for k, v in self.calls.get(call_id, {}).items() if v is not None})
        if kind == "attempt_finished":
            for ref in event.get("evaluation_refs") or []:
                evaluated = self.scores.get(ref.get("evaluation_id"), {})
                for label in ("parent", "candidate"):
                    version = shared.get(label + "_snapshot_id")
                    if version and evaluated.get("snapshot_id") == version:
                        shared[label + "_metrics"] = evaluated["metrics"]
        return {**shared, **event}
