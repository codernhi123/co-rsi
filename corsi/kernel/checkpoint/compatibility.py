# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Identify the public manifest version and dispatch to its reader."""

from corsi.kernel.checkpoint.binding import checkpoint_for
from corsi.kernel.checkpoint.manifest import LEGACY_SCHEMA, SCHEMA_VERSION, load_payload
from corsi.kernel.dispatch.worker import decode


def accepts(method, producer, schema):
    if schema not in (LEGACY_SCHEMA, SCHEMA_VERSION):
        return False
    if method == producer:
        return True
    receiver = checkpoint_for(method)
    return producer in receiver.readable_from


def normalize(directory, manifest):
    """Return one view of a schema 1 or schema 2 manifest. Unknown versions are rejected."""
    schema = manifest.get("schema_version")
    if schema == SCHEMA_VERSION:
        return _schema_two(directory, manifest)
    if schema == LEGACY_SCHEMA:
        return _schema_one(manifest)
    raise ValueError(f"Unsupported checkpoint schema: {schema}")


def _schema_two(directory, manifest):
    algorithm = manifest.get("algorithm")
    if not isinstance(algorithm, dict) or "id" not in algorithm or "state" not in algorithm:
        raise ValueError("Checkpoint algorithm reference is incomplete")
    position = manifest.get("position") or {}
    continuation = manifest.get("continuation") or {}
    completed = position.get("completed", manifest.get("completed_round"))
    if not isinstance(completed, int):
        raise ValueError("Checkpoint position is incomplete")
    payload = load_payload(directory, manifest)
    method = algorithm["id"]
    return dict(
        schema_version=SCHEMA_VERSION,
        source_run_id=manifest["source_run_id"],
        checkpoint_id=manifest["checkpoint_id"],
        method=method,
        completed_round=completed,
        next_round=completed + 1,
        state_version=algorithm.get("state_version", 1),
        state=payload,
        requested_snapshots=list(manifest.get("requested_snapshots") or ()),
        snapshots=list(manifest.get("snapshots") or ()),
        evaluations=list(manifest.get("evaluations") or ()),
        changes=dict(manifest.get("changes") or {}),
        candidate_nodes=list(manifest.get("candidate_nodes") or ()),
        experiences=list(manifest.get("experiences") or ()),
        metric_calls=continuation.get("metric_calls", manifest.get("metric_calls", 0)),
        planning_run_id=continuation.get("planning_run_id", manifest.get("planning_run_id")),
        through_sequence=continuation.get("through_sequence"),
    )


def _schema_one(manifest):
    required = ("method", "completed_round", "state", "snapshots", "evaluations")
    missing = [key for key in required if key not in manifest]
    if missing:
        raise ValueError(f"Checkpoint schema 1 is missing {missing[0]}")
    return dict(
        schema_version=LEGACY_SCHEMA,
        source_run_id=manifest.get("source_run_id"),
        checkpoint_id=manifest.get("checkpoint_id"),
        method=manifest["method"],
        completed_round=manifest["completed_round"],
        next_round=manifest.get("next_round", manifest["completed_round"] + 1),
        state_version=1,
        state=decode(manifest["state"]),
        requested_snapshots=list(manifest.get("requested_snapshots") or ()),
        snapshots=list(manifest.get("snapshots") or ()),
        evaluations=list(manifest.get("evaluations") or ()),
        changes=dict(manifest.get("changes") or {}),
        candidate_nodes=list(manifest.get("candidate_nodes") or ()),
        experiences=list(manifest.get("experiences") or ()),
        metric_calls=manifest.get("metric_calls", 0),
        planning_run_id=manifest.get("planning_run_id"),
        through_sequence=None,
        legacy=True,
    )
