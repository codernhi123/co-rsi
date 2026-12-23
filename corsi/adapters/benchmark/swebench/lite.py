# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pinned SWE-bench Lite data for explicitly selected local Train/Val/Test roles."""

from collections import Counter
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import encode, fetch_sources
from corsi.substrate.json_io import load_json_strict

FILENAME = "test.parquet"


def definition():
    return load_json_strict((Path(__file__).parent / "assets/source.json").read_bytes())


def validate_selection(instances, counts, *, label="SWE-bench Lite"):
    """Require an explicit, disjoint set of instance IDs for every local split."""
    if not isinstance(instances, dict) or set(instances) != {"train", "val", "test"}:
        raise ValueError(f"{label} requires explicit train, val and test instance lists")
    if any(
        not isinstance(ids, list) or not all(isinstance(task, str) and task for task in ids)
        for ids in instances.values()
    ):
        raise ValueError(f"{label} instances must be nonempty identifiers in lists")
    selected = [task for ids in instances.values() for task in ids]
    if not selected or len(set(selected)) != len(selected):
        raise ValueError(f"{label} roles must contain distinct tasks")
    if not isinstance(counts, dict) or any(type(count) is not int for count in counts.values()):
        raise ValueError(f"{label} requires integer split counts")
    if {split: len(ids) for split, ids in instances.items()} != counts:
        raise ValueError(f"{label} instance selection differs from the configured counts")


def build_manifest(raw, instances, *, workspace, cancelled):
    """Bind the selected rows to trusted checkout artifacts without exposing labels to Target."""
    import pyarrow.parquet as parquet

    table = parquet.read_table(Path(raw) / FILENAME)
    rows = table.to_pylist()
    if any(count != 1 for count in Counter(row["instance_id"] for row in rows).values()):
        raise ValueError("SWE-bench Lite dataset contains duplicate instance identities")
    by_id = {row["instance_id"]: row for row in rows}
    unknown = sorted({task for tasks in instances.values() for task in tasks} - by_id.keys())
    if unknown:
        raise ValueError("Unknown SWE-bench Lite instances: " + ", ".join(unknown))
    result = []
    for split, tasks in instances.items():
        for task in tasks:
            if cancelled():
                raise InterruptedError("SWE-bench Lite preparation cancelled")
            row = by_id.get(task)
            if row is None:
                raise KeyError(task)
            result.append(
                dict(
                    split=split,
                    instance=row,
                    workspace_artifact=workspace(row["repo"], row["base_commit"]),
                )
            )
    return result


def prepare(destination, cache, instances, *, offline, cancelled):
    from .official import prepare_dependencies
    from .workspace_source import cached_checkout

    raw = fetch_sources(definition(), cache, offline=offline, cancelled=cancelled)
    rows = build_manifest(
        raw,
        instances,
        cancelled=cancelled,
        workspace=lambda repo, commit: cached_checkout(repo, commit, offline=offline, cancelled=cancelled),
    )
    prepare_dependencies((row["instance"] for row in rows), offline=offline, cancelled=cancelled)
    destination = Path(destination)
    destination.mkdir()
    (destination / "manifest.json").write_bytes(encode(rows))
