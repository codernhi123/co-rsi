# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pinned AIME sources, deterministic native-role splits and drift checking.

Raw labels stay in the preparation/benchmark domain, outside Agent snapshots.
No datasets library, Judge, or alternate RSI runner is needed.
"""

import re
import sys
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode, fetch_sources, full_pool
from corsi.adapters.benchmark.split_dataset import SplitDataset
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular


def definition():
    return load_json_strict((Path(__file__).parent / "assets/source.json").read_bytes())


def extract_answer(text):
    # FlashRSI final_integer_v1: last box, otherwise last nonempty line.
    boxes = list(re.finditer(r"\\(?:boxed|fbox)\s*\{", text))
    if boxes:
        value, closed, _ = text[boxes[-1].end():].partition("}")
        if not closed:
            return None
    else:
        lines = text.strip().splitlines()
        value = lines[-1] if lines else ""
    value = value.strip()
    return str(int(value)) if re.fullmatch(r"[0-9]{1,3}", value) else None


def sources(cache, *, offline=False, cancelled=lambda: False):
    return fetch_sources(definition(), cache, offline=offline, cancelled=cancelled)


def build(raw, *, counts, seed, prompt_protocol=None):
    counts = dict(counts)
    if prompt_protocol not in (None, "flashrsi-v1"):
        raise ValueError("Unknown AIME prompt protocol")
    use_all = full_pool(counts)
    if not use_all and (
        set(counts) != {"train", "val", "test"} or any(type(n) is not int or n < 1 for n in counts.values())
    ):
        raise ValueError("AIME needs positive Train/Validation/Test counts")
    if type(seed) is not int:
        raise ValueError("Dataset seed must be an integer")
    source = definition()
    blobs = {name: read_regular(raw, name) for name in source["files"]}
    if any(digest(blobs.get(name, b"")) != entry["sha256"] for name, entry in source["files"].items()):
        raise ValueError("AIME raw source checksum mismatch")
    pools, seen = {}, set()
    for year in (2025, 2026):
        pool = []
        ids = set()
        for line in blobs.get(f"aime{year}.jsonl", b"").decode("utf-8").splitlines():
            row = load_json_strict(line)
            invalid = "Invalid AIME source row"
            if not isinstance(row, dict) or set(row) != {"problem", "answer", "id"}:
                raise ValueError(invalid)
            if not isinstance(row["problem"], str) or not row["problem"].strip():
                raise ValueError(invalid)
            is_valid_id = not isinstance(row["id"], bool) and isinstance(row["id"], (int, str))
            if not is_valid_id or not str(row["id"]).strip():
                raise ValueError(invalid)
            if isinstance(row["answer"], bool) or not isinstance(row["answer"], (int, str)):
                raise ValueError(invalid)
            normalized = " ".join(row["problem"].split()).casefold()
            if normalized in seen:
                raise ValueError("Duplicate content across AIME pools")
            seen.add(normalized)
            expected = extract_answer(str(row["answer"]))
            if expected is None:
                raise ValueError("AIME reference must be an integer from 0 to 999")
            task_id = f"aime{year}:{row['id']}"
            if task_id in ids:
                raise ValueError("Duplicate AIME task ID")
            ids.add(task_id)
            pool.append(
                dict(
                    task_id=task_id,
                    group=digest(normalized.encode()),
                    prompt=row["problem"]
                    + "\n\n"
                    + ("Solve the problem. " if prompt_protocol else "")
                    + "End with the integer answer from 0 to 999 in \\boxed{...}.",
                    expected=expected,
                    grading="aime",
                )
            )
        pools[year] = sorted(pool, key=lambda row: (digest(f"{seed}:{row['task_id']}".encode()), row["task_id"]))
    if use_all:
        if not pools[2025] or len(pools[2026]) < 2:
            raise ValueError("AIME full pool needs Train and separate Validation and Test examples")
        val = min(10, len(pools[2026]) - 1)
        counts = dict(train=len(pools[2025]), val=val, test=len(pools[2026]) - val)
    n, m = counts["train"], counts["val"]
    if n > len(pools[2025]) or m + counts["test"] > len(pools[2026]):
        raise ValueError("Not enough AIME examples for requested counts")
    selected = dict(train=pools[2025][:n], val=pools[2026][:m], test=pools[2026][m:m + counts["test"]])
    files = {split + ".jsonl": b"\n".join(encode(row) for row in rows) + b"\n" for split, rows in selected.items()}
    manifest = dict(
        schema_version=1,
        dataset="aime",
        source=source,
        seed=seed,
        counts=counts,
        members={split: [row["task_id"] for row in rows] for split, rows in selected.items()},
        sha256={name: digest(data) for name, data in files.items()},
    )
    if prompt_protocol is not None:
        manifest["prompt_protocol"] = prompt_protocol
    return manifest, files, blobs


def write_dataset(destination, raw, *, counts, seed, prompt_protocol=None):
    manifest, files, blobs = build(raw, counts=counts, seed=seed, prompt_protocol=prompt_protocol)
    root = Path(destination)
    root.mkdir(exist_ok=False)
    (root / "raw").mkdir()
    for name, data in blobs.items():
        (root / "raw" / name).write_bytes(data)
    for name, data in files.items():
        (root / name).write_bytes(data)
    (root / "manifest.json").write_bytes(encode(manifest))
    return manifest


def verify_dataset(manifest_path):
    manifest, _ = _verified_files(manifest_path)
    return manifest


def verified_splits(manifest_path):
    manifest, files = _verified_files(manifest_path)
    splits = {
        name.removesuffix(".jsonl"): [
            load_json_strict(line) for line in payload.decode("utf-8").split("\n") if line.strip()
        ]
        for name, payload in files.items()
    }
    return manifest, splits


def _verified_files(manifest_path):
    root = Path(manifest_path).parent
    manifest = load_json_strict(read_regular(root, Path(manifest_path).name))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("counts"), dict):
        raise ValueError("Invalid AIME split manifest")
    expected, files, _ = build(
        root / "raw",
        counts=manifest["counts"],
        seed=manifest.get("seed"),
        prompt_protocol=manifest.get("prompt_protocol"),
    )
    if manifest != expected or any(read_regular(root, name) != payload for name, payload in files.items()):
        raise ValueError("AIME dataset or manifest changed")
    return manifest, files


DATASET = SplitDataset(sys.modules[__name__], supports_full_pool=True, options=("prompt_protocol",))
