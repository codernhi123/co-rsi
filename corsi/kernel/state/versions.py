# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared projection separating search membership, current execution and delivery."""

import json

from corsi.substrate.storage._archive_storage import read_regular


def version_state(archive, *, events=None):
    current = selected = None
    activated = False
    pool = []
    source = (row["event"] for row in archive.history()) if events is None else events
    for e in source:
        if e["kind"] == "snapshot_recorded" and "attempt_id" not in e and current is None:
            current = e["snapshot"]["snapshot_id"]
            pool.append(current)
        if (
            e["kind"] == "attempt_finished"
            and e["status"] in ("admitted", "updated", "promoted")
            and not e.get("metadata", {}).get("evolution_round")
        ):
            pool.append(e["candidate"]["snapshot_id"])
        key = e.get("metadata", {}).get("key", "")
        if e["kind"] == "runtime_recorded" and key.startswith("evolution-round:") and key.endswith(":commit"):
            value = json.loads(read_regular(archive.directory, e["artifacts"][0]["path"]))
            pool.extend(value["retained"])
            selected = current = value["selected"]
        if e["kind"] == "runtime_recorded" and key.startswith("runstate:retain:"):
            value = json.loads(read_regular(archive.directory, e["artifacts"][0]["path"]))
            retained_id = value.get("snapshot_id")
            if retained_id:
                pool.append(retained_id)

        if e["kind"] == "checkpoint_imported":
            pool.extend(e["metadata"]["population"])
            if e["metadata"].get("current_version"):
                current = e["metadata"]["current_version"]
                if e["metadata"].get("method") == "tree_exploration":
                    selected = current
                activated = True
        if e["kind"] == "version_activated":
            current = e["snapshot"]["snapshot_id"]
            activated = True
        if e["kind"] == "version_promoted":
            selected = e["snapshot"]["snapshot_id"]
            pool.append(selected)
            if not activated:
                current = selected
    if selected is None:
        final = archive.get("runtime:run:finished")
        if final is not None:
            ref = final["event"]["artifacts"][0]
            selected = json.loads(read_regular(archive.directory, ref["path"])).get("selected_version")
            if not activated:
                current = selected
    return dict(current_version=current, population=list(dict.fromkeys(pool)), selected_version=selected)


def activate(kernel, snapshot_id, key):
    kernel.journal.event(key, "version_activated", snapshot=kernel.snapshot_reference(snapshot_id))


def promote(kernel, snapshot_id, key):
    kernel.journal.event(key, "version_promoted", snapshot=kernel.snapshot_reference(snapshot_id))
    kernel.snapshots.pins.pin(
        "snapshot",
        snapshot_id,
        reason="promoted",
        owner=key,
        run_id=kernel.archive.run_id,
    )
