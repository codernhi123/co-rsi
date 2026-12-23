# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Collect dependencies, save algorithm state, and commit one round."""

import json

from corsi.contracts.models import screened_versions
from corsi.kernel.checkpoint.algorithm import encode_state
from corsi.kernel.checkpoint.binding import checkpoint_for
from corsi.kernel.checkpoint.manifest import (
    build_manifest,
    encode_payload,
    manifest_path,
    payload_digest,
    state_path,
)
from corsi.substrate.storage._archive_storage import artifact_digest, read_regular

_LINEAGE_FIELDS = (
    "node_id",
    "attempt_id",
    "parent_snapshot_id",
    "generation",
    "decision_evaluations",
    "search_decision",
    "snapshot_id",
    "status",
    "parent_node_id",
    "promoted",
    "batch_id",
    "slot",
    "source_attempt",
    "evaluations",
    "round",
)
_TREE_FIELDS = _LINEAGE_FIELDS + ("direction", "selection_reason", "evolution_round", "reason")


def publish(kernel, method, index, state, snapshots, *, baseline="baseline"):
    archive, journal = kernel.archive, kernel.journal
    if archive.get("runtime:recipe:identity") is None:
        return None
    checkpoint = checkpoint_for(method)
    key = f"round:{index + 1}"
    completed = index + 1
    path = manifest_path(completed)
    try:
        saved = checkpoint.dump(state, index=index, baseline=baseline)
    except (KeyError, TypeError, ValueError):
        if (archive.directory / path).exists():
            raise ValueError(f"Checkpoint content conflict: {key}") from None
        raise
    payload = encode_state(saved.payload) if not _json_ready(saved.payload) else saved.payload
    requested = _ordered(list(saved.snapshots) + list(snapshots))
    metadata = dict(checkpoint_id=key, method=method, completed_round=completed)
    if (archive.directory / path).exists():
        return _reuse(kernel, path, method, payload, requested, key, metadata)
    inherited = journal.get("branch:state")
    selected = set(requested)
    selected.add(journal.get("run")["root_id"])
    histories = (state.get("history", ()), *state.get("role_history", {}).values())
    if checkpoint.screened_history:
        for history in histories:
            selected.update(screened_versions(history))
    nodes, through, history_reports = _lineage(kernel, checkpoint, index, archive)
    for node in nodes:
        snapshot = node["snapshot_id"]
        if snapshot is not None:
            selected.add(snapshot)
    required = set(saved.evaluations)
    required.add(baseline)
    for evaluation_id in saved.evaluations:
        if archive.evaluation(evaluation_id) is None:
            raise ValueError(f"Checkpoint evaluation missing: {evaluation_id}")
    records, latest = {}, {}
    for row in archive.query(kind="evaluation_recorded"):
        if through is not None and row["sequence"] > through:
            continue
        event = row["event"]
        sid, purpose, evaluation_id = (event["snapshot"]["snapshot_id"], event["purpose"], event["evaluation_id"])
        if not event.get("metadata", {}).get("complete") or event.get("metadata", {}).get("invocation") == "manual":
            continue
        if evaluation_id in required:
            selected.add(sid)
            records[evaluation_id] = row["sequence"]
        if sid in selected and (nodes or checkpoint.attach_without_nodes):
            if purpose == "train" or (purpose == "val" and history_reports):
                records[evaluation_id] = row["sequence"]
            elif purpose == "val" and sid in requested:
                latest[sid] = (evaluation_id, row["sequence"])
    records.update(latest.values())
    changes = {}
    for attempt in (attempt for history in histories for attempt in history):
        saved_change = journal.get(f"{attempt.attempt_id}:change-summary")
        if saved_change is None and inherited:
            saved_change = inherited["changes"].get(attempt.attempt_id)
        if saved_change is not None:
            changes[attempt.attempt_id] = saved_change
    experiences = kernel.experiences()
    if checkpoint.filter_experiences:
        attempts = {attempt.attempt_id for attempt in state["history"]}
        experiences = [row for row in experiences if row["attempt_id"] in attempts]
    prior_metrics = inherited["metric_calls"] if inherited else 0
    from corsi.kernel.evaluation.facts import metric_calls

    digest = payload_digest(payload)
    state_file = state_path(completed)
    state_bytes = encode_payload(payload)
    if (archive.directory / state_file).exists():
        existing = read_regular(archive.directory, state_file)
        if existing != state_bytes:
            raise ValueError(f"Checkpoint content conflict: {key}")
    else:
        archive.write_artifact(state_file, state_bytes)
    through_sequence = through if through is not None else _latest_sequence(archive)
    value = build_manifest(
        source_run_id=archive.run_id,
        checkpoint_id=key,
        method=method,
        completed_round=completed,
        state_version=checkpoint.state_version,
        state_digest=digest,
        requested_snapshots=requested,
        snapshots=[
            dict(
                path=f"snapshots/{sid}.json",
                sha256=artifact_digest(archive.directory, f"snapshots/{sid}.json"),
            )
            for sid in sorted(selected)
        ],
        evaluations=sorted(records, key=records.__getitem__),
        changes=changes,
        candidate_nodes=nodes,
        experiences=experiences,
        metric_calls=metric_calls(kernel, through=through) + prior_metrics,
        planning_run_id=inherited.get("planning_run_id", archive.run_id) if inherited else archive.run_id,
        through_sequence=through_sequence,
    )
    artifact = archive.write_json_artifact(path, value)
    kernel.checkpoint("checkpoint:before-commit")
    journal.event(f"checkpoint:{key}", "checkpoint_committed", artifacts=[artifact], metadata=metadata)
    return value


def _reuse(kernel, path, method, payload, requested, key, metadata):
    from corsi.kernel.checkpoint.compatibility import normalize

    archive, journal = kernel.archive, kernel.journal
    raw = json.loads(read_regular(archive.directory, path))
    value = normalize(archive.directory, raw)
    comparable = encode_state(value["state"]) if value.get("legacy") else value["state"]
    if value.get("legacy"):
        same_snapshots = sorted(value["requested_snapshots"]) == sorted(requested)
    else:
        same_snapshots = list(value["requested_snapshots"]) == list(requested)
    if comparable != payload or value["method"] != method or not same_snapshots:
        raise ValueError(f"Checkpoint content conflict: {key}")
    artifact = dict(path=path, sha256=artifact_digest(archive.directory, path))
    journal.event(f"checkpoint:{key}", "checkpoint_committed", artifacts=[artifact], metadata=metadata)
    return raw


def _json_ready(payload):
    try:
        json.dumps(payload)
    except TypeError:
        return False
    return True


def _ordered(values):
    seen = []
    for value in values:
        if value is not None and value not in seen:
            seen.append(value)
    return seen


def _latest_sequence(archive):
    rows = archive.history()
    return rows[-1]["sequence"] if rows else 0


def _lineage(kernel, checkpoint, index, archive):
    diagnostic = kernel.operators.get("diagnose", {})
    diagnosis_history = diagnostic.get("config", {}).get("history_enabled")
    mode = checkpoint.lineage_mode(diagnosis_history)
    if mode is None:
        return [], None, False
    history_reports = False
    if diagnosis_history:
        from corsi.kernel.runtime import operator_class

        history_reports = not getattr(operator_class(diagnostic), "comparable_train_history", False)
    fields = _TREE_FIELDS if mode == "tree" else _LINEAGE_FIELDS
    if mode == "tree":
        # A recovered older round must exclude future attempts and evaluations.
        commit = archive.get(f"runtime:evolution-round:round-{index}:commit")
        if commit is None:
            raise ValueError("Tree checkpoint requires a committed evolution round")
        through = commit["sequence"]
        events = []
        for row in archive.history():
            if row["sequence"] <= through and row["event"].get("metadata", {}).get("invocation") != "manual":
                events.append(row["event"])
        from corsi.kernel.state.candidates import CandidateTree

        candidates = CandidateTree(archive, events=events).committed_nodes()
    else:
        through = None
        from corsi.kernel.state.candidates import CandidateTree

        candidates = CandidateTree(archive).query()
    nodes = []
    for node in candidates:
        snapshot = node["snapshot_id"]
        if snapshot is None and mode != "tree":
            continue
        nodes.append({key: node[key] for key in fields if key in node})
    return nodes, through, history_reports
