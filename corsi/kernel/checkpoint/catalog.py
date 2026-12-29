# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Read branch points from formal archive records."""

import json
import re
from contextlib import ExitStack
from pathlib import Path

from corsi.kernel.assembly import _rules, recipe_identity_path
from corsi.kernel.checkpoint.binding import checkpoint_for
from corsi.kernel.state.run import validate
from corsi.substrate.process.pythonpath import WorkspaceImportScope, active_pythonpath_override
from corsi.substrate.storage._archive_storage import read_regular
from corsi.substrate.storage.archive import Archive
from corsi.substrate.storage.snapshot_store import SnapshotStore


def open_source(directory):
    directory = Path(directory).resolve()
    if (directory / "reports/experiment.json").is_file():
        directory /= "run"
    identity = json.loads(read_regular(directory, recipe_identity_path()))
    validate(directory, identity)
    run_id = identity["run_id"]
    store = SnapshotStore(directory, _rules(identity["config"]["target"]), create=False)
    archive = Archive(directory, run_id, snapshots={run_id: store}, read_only=True)
    archive.reload()
    if archive.get("runtime:recipe:identity") is None:
        raise ValueError("Source Recipe identity is not committed")
    recorded = committed(archive, "recipe:identity")
    if recorded != identity:
        raise ValueError("Source Recipe identity differs from its archive")
    from corsi.kernel.component_identity import recipe_identity

    return archive, store, recipe_identity(identity)


def committed(archive, key):
    row = archive.get(f"runtime:{key}")
    if row is None:
        raise ValueError(f"Source lacks committed {key}")
    return _value(archive, row["event"])


def _value(archive, event):
    return json.loads(read_regular(archive.directory, event["artifacts"][0]["path"]))


def candidates(archive, method, *, allow_fallback=False):
    codec = checkpoint_for(method, allow_fallback=allow_fallback)
    rounds = codec.decision_rounds(archive)
    nodes = {}
    for node in codec.projections(archive):
        node_id = node["node_id"]
        match = re.fullmatch(r"batch-(\d+)", node.get("batch_id", "")) or re.match(
            r"attempt-(\d+)(?:-|$)",
            node_id,
        )
        round_number = codec.round_number(node, match, rounds)
        snapshot = node["snapshot_id"] or (node["parent_snapshot_id"] if node["status"] == "no_change" else None)
        scores = {}
        for evaluation in node["evaluations"]:
            if evaluation["complete"] and evaluation["snapshot_id"] == snapshot:
                scores[evaluation["purpose"]] = evaluation["metrics"]
        nodes[node_id] = dict(
            source_run_id=archive.run_id,
            node_id=node_id,
            snapshot_id=snapshot,
            status=node["status"],
            parent_node_id=node["parent_node_id"],
            round=round_number,
            slot=node.get("slot"),
            scores=scores,
        )
    for row in archive.query(kind="snapshot_recorded"):
        event = row["event"]
        if event["record_id"].startswith("branch:snapshot:") and not any(
            node["snapshot_id"] == event["snapshot"]["snapshot_id"] for node in nodes.values()
        ):
            point = event["record_id"]
            nodes[point] = dict(
                source_run_id=archive.run_id,
                node_id=point,
                snapshot_id=event["snapshot"]["snapshot_id"],
                status="inherited",
                parent_node_id=None,
                round=None,
                slot=None,
                scores={},
            )
    return nodes


def checkpoints(archive):
    return {
        row["event"]["metadata"]["checkpoint_id"]: row["event"] for row in archive.query(kind="checkpoint_committed")
    }


def history(directory):
    archive, _, identity = open_source(directory)
    override = active_pythonpath_override()
    if override is not None:
        scope_paths = list(override)
    else:
        scope_paths = [
            entry
            for entry in (identity["config"].get("pythonpath") or ())
            if isinstance(entry, str) and entry and Path(entry).is_dir()
        ]
    with ExitStack() as stack:
        if scope_paths:
            stack.enter_context(WorkspaceImportScope(scope_paths))
        return dict(
            source_run_id=archive.run_id,
            candidates=list(
                candidates(archive, identity["config"]["orchestrator"], allow_fallback=True).values()
            ),
            checkpoints=[
                dict(source_run_id=archive.run_id, **event["metadata"]) for event in checkpoints(archive).values()
            ],
        )


def select(archive, method, *, source_run_id, node_id=None, snapshot_id=None, checkpoint_id=None):
    if source_run_id != archive.run_id:
        raise ValueError("Selected source_run_id does not match the archive")
    if sum(value is not None for value in (node_id, checkpoint_id)) != 1:
        raise ValueError("Select exactly one node_id or checkpoint_id")
    if checkpoint_id is not None:
        event = checkpoints(archive).get(checkpoint_id)
        if event is None or snapshot_id is not None:
            raise ValueError("Select a committed checkpoint without snapshot_id")
        return dict(source_run_id=source_run_id, checkpoint_id=checkpoint_id), _value(archive, event)
    node = candidates(archive, method).get(node_id)
    if not snapshot_id or node is None or node["snapshot_id"] != snapshot_id:
        raise ValueError("Selected node does not own the specified snapshot")
    return dict(source_run_id=source_run_id, node_id=node_id, snapshot_id=snapshot_id), None
