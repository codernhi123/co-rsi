# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pinned SWE-bench Verified source and reproducible local role selection."""

from hashlib import sha256
from pathlib import Path

from corsi.adapters.benchmarks.pinned_data import encode, fetch_sources
from corsi.substrate.json_io import load_json_strict

from . import lite

EXPECTED_SIZE = 500


def definition():
    return load_json_strict((Path(__file__).parent / "assets/verified_source.json").read_bytes())


def validate_selection(instances, counts):
    if sum(counts.values()) > EXPECTED_SIZE:
        raise ValueError("SWE-bench Verified has only 500 instances")
    if instances is not None:
        lite.validate_selection(instances, counts, label="SWE-bench Verified")


def _selection(raw, counts, seed, *, local_images=None):
    import pyarrow.parquet as parquet

    ids = parquet.read_table(Path(raw) / lite.FILENAME, columns=["instance_id"]).column("instance_id").to_pylist()
    if len(ids) != EXPECTED_SIZE or any(not isinstance(value, str) or not value for value in ids):
        raise ValueError("Unexpected SWE-bench Verified dataset membership")
    if len(set(ids)) != EXPECTED_SIZE:
        raise ValueError("SWE-bench Verified dataset contains duplicate instances")
    if local_images is not None:
        from .local_images import available_instances

        ids = available_instances(ids, local_images)
        if len(ids) < sum(counts.values()):
            raise ValueError("Not enough local SWE-bench Verified images for the requested split counts")
    ordered = sorted(ids, key=lambda value: (sha256(f"{seed}:{value}".encode()).digest(), value))
    selected, offset = {}, 0
    for split in ("train", "val", "test"):
        end = offset + counts[split]
        selected[split] = ordered[offset:end]
        offset = end
    return selected


def prepare(destination, cache, instances, counts, seed, *, offline, cancelled, local_images=None):
    from .official import prepare_dependencies
    from .workspace_source import cached_checkout

    raw = fetch_sources(definition(), cache, offline=offline, cancelled=cancelled)
    if cancelled():
        raise InterruptedError("SWE-bench Verified preparation cancelled")
    selected = instances if instances is not None else _selection(raw, counts, seed, local_images=local_images)
    rows = lite.build_manifest(
        raw,
        selected,
        cancelled=cancelled,
        workspace=lambda repo, commit: cached_checkout(repo, commit, offline=offline, cancelled=cancelled),
    )
    prepare_dependencies((row["instance"] for row in rows), offline=offline, cancelled=cancelled)
    destination = Path(destination)
    destination.mkdir()
    (destination / "manifest.json").write_bytes(encode(rows))
