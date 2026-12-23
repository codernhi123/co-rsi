# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""GPQA Main for development, with the entire Diamond subset reserved for Test."""

import csv
import io
import sys
from pathlib import Path
from zipfile import ZipFile

from corsi.adapters.benchmark.pinned_data import digest, encode, fetch_sources, full_pool
from corsi.adapters.benchmark.split_dataset import SplitDataset
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

REVISION = "56686c06f5e19865c153de0fdb11be3890014df7"
FILE = "dataset.zip"
SPLITS = ("train", "val", "test")
FIELDS = ("Question", "Correct Answer", "Incorrect Answer 1", "Incorrect Answer 2", "Incorrect Answer 3")


def definition():
    return dict(
        benchmark="GPQA", cache_key="gpqa-" + REVISION[:12],
        files={FILE: dict(
            url=f"https://raw.githubusercontent.com/idavidrein/gpqa/{REVISION}/{FILE}",
            sha256="461ae7329f15a3e35f8184d2dac24b990f34fdf12f366ca4062d8e6638cd08dc",
        )},
    )


def sources(cache, *, offline=False, cancelled=lambda: False):
    return fetch_sources(definition(), cache, offline=offline, cancelled=cancelled)


def _records(archive, variant):
    records = {}
    with archive.open(f"dataset/gpqa_{variant}.csv") as stream:
        for row in csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig", newline="")):
            key = (row.get("Record ID") or "").strip()
            fields = tuple((row.get(k) or "").strip() for k in FIELDS)
            if not key or key in records or not all(fields):
                raise ValueError("Invalid GPQA record")
            records[key] = fields
    return records


def _pools(blob):
    with ZipFile(io.BytesIO(blob)) as archive:
        # Public archive passphrase published by the authors in the upstream README.
        archive.setpassword(b"deserted-untie-orchid")
        main = _records(archive, "main")
        diamond = _records(archive, "diamond")
    if not diamond or any(main.get(k) != row for k, row in diamond.items()):
        raise ValueError("GPQA Diamond must be a subset of Main")
    if len({" ".join(row[0].split()).casefold() for row in main.values()}) != len(main):
        raise ValueError("Duplicate GPQA question")
    # Preserve case in scientific notation. Repeated distractors alone do not affect the correct label.
    excluded = sorted(k for k, row in main.items() if row[1] in row[2:])
    if set(excluded).intersection(diamond):
        raise ValueError("Ambiguous GPQA Diamond answer")
    dev = sorted(main.keys() - diamond.keys() - set(excluded), key=lambda k: digest(encode(["dev", k])))
    # Keep membership fixed across sampling seeds, counts and baseline/evolution runs.
    boundary = (len(dev) * 4) // 5
    pools = dict(train=dev[:boundary], val=dev[boundary:], test=list(diamond))
    return main, pools, excluded


def _task(key, row, seed):
    question, *choices = row
    order = sorted(range(4), key=lambda i: digest(encode(["choices", seed, key, choices[i]])))
    options = "\n".join(f"{label}. {choices[i]}" for label, i in zip("ABCD", order, strict=True))
    return dict(
        task_id=f"gpqa:{key}",
        prompt=f"{question}\n\n{options}\n\nReturn the letter of the correct answer (A, B, C, or D).",
        answer="ABCD"[order.index(0)],
    )


def build(raw, *, counts, seed):
    source = definition()
    blob = read_regular(Path(raw), FILE)
    expected_sha = source.get("files", {}).get(FILE, {}).get("sha256")
    if digest(blob) != expected_sha:
        raise ValueError("GPQA source checksum mismatch")
    if type(seed) is not int or not isinstance(counts, dict) or set(counts) != set(SPLITS):
        raise ValueError("Invalid GPQA seed or roles")
    main, pools, excluded = _pools(blob)
    members, files = {}, {}
    for split, pool in pools.items():
        n = len(pool) if full_pool(counts) else counts.get(split)
        if type(n) is not int or not 0 < n <= len(pool):
            raise ValueError(f"Invalid GPQA {split} count (1..{len(pool)})")
        selected = sorted(pool, key=lambda key: digest(encode(["sample", seed, key])))[:n]
        tasks = [_task(key, main.get(key), seed) for key in selected]
        members[split] = [task.get("task_id") for task in tasks]
        files[split + ".jsonl"] = b"".join(encode(task) + b"\n" for task in tasks)
    manifest = dict(
        schema_version=1, dataset="gpqa", source=source, seed=seed, members=members,
        counts={s: len(ids) for s, ids in members.items()}, excluded_ambiguous_ids=excluded,
        sha256={name: digest(payload) for name, payload in files.items()},
    )
    return manifest, files, {FILE: blob}


def write_dataset(destination, raw, *, counts, seed):
    manifest, files, blobs = build(raw, counts=counts, seed=seed)
    root = Path(destination)
    root.mkdir(exist_ok=False)
    (root / "raw").mkdir()
    (root / "raw" / FILE).write_bytes(blobs.get(FILE, b""))
    for name, payload in files.items():
        (root / name).write_bytes(payload)
    (root / "manifest.json").write_bytes(encode(manifest))
    return manifest


def verified_splits(manifest_path):
    path = Path(manifest_path)
    manifest = load_json_strict(read_regular(path.parent, path.name))
    if not isinstance(manifest, dict):
        raise ValueError("GPQA manifest or data changed")
    expected, files, _ = build(path.parent / "raw", counts=manifest.get("counts"), seed=manifest.get("seed"))
    if encode(expected) != encode(manifest) or any(read_regular(path.parent, k) != v for k, v in files.items()):
        raise ValueError("GPQA manifest or data changed")
    return manifest, {
        k.removesuffix(".jsonl"): [load_json_strict(line) for line in v.splitlines()] for k, v in files.items()
    }


def verify_dataset(manifest_path):
    return verified_splits(manifest_path)[0]


DATASET = SplitDataset(sys.modules[__name__], supports_full_pool=True)
