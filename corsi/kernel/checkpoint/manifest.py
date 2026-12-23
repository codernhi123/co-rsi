# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Encode, read, and structurally check the public round manifest."""

import hashlib
import json

from corsi.substrate.storage._archive_storage import artifact_digest, encode_json, read_regular

LEGACY_SCHEMA = 1
SCHEMA_VERSION = 2


def state_path(completed_round):
    return f"checkpoints/round-{completed_round}.state.json"


def manifest_path(completed_round):
    return f"checkpoints/round-{completed_round}.json"


def encode_payload(payload):
    return encode_json(payload)


def payload_digest(payload):
    return hashlib.sha256(encode_payload(payload)).hexdigest()


def build_manifest(
    *,
    source_run_id,
    checkpoint_id,
    method,
    completed_round,
    state_version,
    state_digest,
    requested_snapshots,
    snapshots,
    evaluations,
    changes,
    candidate_nodes,
    experiences,
    metric_calls,
    planning_run_id,
    through_sequence,
):
    return dict(
        schema_version=SCHEMA_VERSION,
        source_run_id=source_run_id,
        checkpoint_id=checkpoint_id,
        position=dict(kind="round", completed=completed_round),
        continuation=dict(
            planning_run_id=planning_run_id,
            metric_calls=metric_calls,
            through_sequence=through_sequence,
        ),
        algorithm=dict(
            id=method,
            state_version=state_version,
            state=dict(
                ref=f"sha256:{state_digest}",
                sha256=state_digest,
                path=state_path(completed_round),
            ),
        ),
        requested_snapshots=list(requested_snapshots),
        snapshots=snapshots,
        evaluations=list(evaluations),
        changes=changes,
        candidate_nodes=candidate_nodes,
        experiences=experiences,
        method=method,
        completed_round=completed_round,
        next_round=completed_round + 1,
        metric_calls=metric_calls,
        planning_run_id=planning_run_id,
    )


def read_state_bytes(directory, reference):
    path = reference["path"]
    data = read_regular(directory, path)
    digest = hashlib.sha256(data).hexdigest()
    if digest != reference["sha256"]:
        raise ValueError(f"Checkpoint state integrity failure: {path}")
    if artifact_digest(directory, path) != reference["sha256"]:
        raise ValueError(f"Checkpoint state integrity failure: {path}")
    return data


def load_payload(directory, manifest):
    reference = manifest["algorithm"]["state"]
    data = read_state_bytes(directory, reference)
    payload = json.loads(data)
    if not isinstance(payload, dict):
        raise ValueError("Checkpoint state must be an object")
    return payload
