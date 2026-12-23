# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Freeze the SkillOpt/SkillAdam task IDs and the original Verified 400 archive."""

import gzip
import io
import sys
import tarfile
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode, fetch_sources, full_pool
from corsi.adapters.benchmark.task_selection import SelectableDataset, bound_members, validate_members
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

REVISION = "ab0b742b0fc95b946f212d80ac7771b5531272e4"
SOURCE = "spreadsheetbench_verified_400"
ARCHIVE = SOURCE + ".tar.gz"
SHA256 = "10ef893dd29cb13ab97143ea787e68cdc9574a13873ab9a54e50b31dc03fc949"
SIZES = {"train": 80, "val": 40, "test": 280}
SPLIT_SHA256 = "962b18c26df648eacfc17ca42a352628ecdd068e51e954287b9a54f7c30bc35a"
SPLIT_FILE = Path(__file__).with_name("assets") / "split.json"
# Pure Python wheels are mounted read-only in both isolated processes, never installed by a task.
WHEELS = {
    "openpyxl-3.1.5-py2.py3-none-any.whl": (
        "c0/da/977ded879c29cbd04de313843e76868e6e13408a94ed6b987245dc7c8506",
        "5282c12b107bffeef825f4617dc029afaf41d0ea60823bbb665ef3079dc79de2",
    ),
    "et_xmlfile-2.0.0-py3-none-any.whl": (
        "c1/8b/5fe2cc11fee489817272089c4203e679c63b570a5aaeb18d852ae3cbba6a",
        "7a91720bc756843502c3b7504c77b8fe44217c85c537d85037f0f536151b2caa",
    ),
    "defusedxml-0.7.1-py2.py3-none-any.whl": (
        "07/6c/aa3f2f849e01cb6a001cd8554a88d4c77c5c1a31c95bdf1cf9301e6d9ef4",
        "a352e7e428770286cc899e2542b6cdaedb2b4953ff269a210103ec58f6198a61",
    ),
}


def definition():
    files = {
        name: dict(url=f"https://files.pythonhosted.org/packages/{prefix}/{name}", sha256=sha)
        for name, (prefix, sha) in WHEELS.items()
    }
    files[ARCHIVE] = dict(
        url=f"https://huggingface.co/datasets/KAKA22/SpreadsheetBench/resolve/{REVISION}/{ARCHIVE}", sha256=SHA256
    )
    return dict(
        benchmark="SpreadsheetBench",
        repository="KAKA22/SpreadsheetBench",
        revision=REVISION,
        cache_key=f"spreadsheetbench-{REVISION}",
        files=files,
        counts=SIZES,
        split_revision="a192a6fb0ac343babb1d2a00226b0cef550aa2a9",
        split_sha256=SPLIT_SHA256,
    )


def sources(cache, *, offline=False, cancelled=lambda: False):
    return fetch_sources(definition(), cache, offline=offline, cancelled=cancelled)


def _pools():
    raw = SPLIT_FILE.read_bytes()
    if digest(raw) != SPLIT_SHA256:
        raise ValueError("Verified 400 split checksum mismatch")
    return load_json_strict(raw)


def selection(counts, seed, members=None):
    pools = _pools()
    ids = sum(pools.values(), [])
    if {k: len(v) for k, v in pools.items()} != SIZES or len(set(ids)) != 400 or type(seed) is not int:
        raise ValueError("Invalid Verified 400 split or seed")
    if members is not None:
        selected = validate_members(members, counts, pools)
        return dict(schema_version=2, source=definition(), counts=counts, seed=seed, members=selected)
    if full_pool(counts):
        counts = SIZES
    if not isinstance(counts, dict) or counts.keys() != SIZES.keys():
        raise ValueError("Expected counts for train, val and test")
    members = {}
    for split, size in SIZES.items():
        n = counts[split]
        if type(n) is not int or not 1 <= n <= size:
            raise ValueError(f"Invalid {split} count for Verified 400")
        pool = pools[split]
        if n < size:
            pool = sorted(pool, key=lambda i, _split=split: digest(f"{seed}:{_split}:{i}".encode()))
        members[split] = pool[:n]
    return dict(schema_version=1, source=definition(), counts=counts, seed=seed, members=members)


def write_dataset(destination, raw, *, counts, seed, members=None):
    manifest = selection(counts, seed, members)
    destination.mkdir(parents=True, exist_ok=False)
    for name, spec in manifest["source"]["files"].items():
        payload = read_regular(raw, name)
        if digest(payload) != spec["sha256"]:
            raise ValueError("SpreadsheetBench source changed during preparation")
        (destination / name).write_bytes(payload)
    (destination / "manifest.json").write_bytes(encode(manifest))
    return manifest


def verified(path, *, selection_sha256=None):
    root = Path(path).parent
    manifest = load_json_strict(read_regular(root, Path(path).name))
    if not isinstance(manifest, dict):
        raise ValueError("Invalid SpreadsheetBench manifest")
    expected = selection(manifest.get("counts"), manifest.get("seed"), bound_members(manifest, selection_sha256))
    if encode(manifest) != encode(expected):
        raise ValueError("SpreadsheetBench split, provenance or selection changed")
    files = {}
    for name, spec in manifest["source"]["files"].items():
        files[name] = read_regular(root, name)
        if digest(files[name]) != spec["sha256"]:
            raise ValueError("SpreadsheetBench source checksum mismatch")
    return manifest, files


def cases(manifest, payload):
    """Never extract upstream archive paths to disk. Five tasks have unnumbered files."""
    if digest(payload) != SHA256:
        raise ValueError("Expected the pinned Verified 400 archive")
    with tarfile.open(fileobj=io.BytesIO(gzip.decompress(payload)), mode="r:") as tar:
        rows = load_json_strict(tar.extractfile(f"{SOURCE}/dataset.json").read())
        by_id = {str(row["id"]): row for row in rows}
        pools = _pools()
        if len(rows) != 400 or set(by_id) != set(sum(pools.values(), [])):
            raise ValueError("Archive and published IDs differ")
        names = set(tar.getnames())
        for split, members in manifest["members"].items():
            for key in members:
                row = by_id.get(key)
                directory = f"{SOURCE}/spreadsheet/{key}/"
                init, gold = f"1_{key}_init.xlsx", f"1_{key}_golden.xlsx"
                # This exact pinned directory has a transposed answer filename.
                if key == "42930":
                    gold = "1_43930_golden.xlsx"
                if directory + init not in names:
                    init, gold = "initial.xlsx", "golden.xlsx"
                if row["spreadsheet_path"] != f"spreadsheet/{key}" or not row["instruction"].strip():
                    raise ValueError("Malformed SpreadsheetBench metadata")
                position = row["answer_position"]
                if row.get("answer_sheet") and "!" not in position:
                    position = f"{row['answer_sheet']}!{position}"
                yield (
                    split,
                    key,
                    row["instruction"],
                    position,
                    (tar.extractfile(directory + init).read(), tar.extractfile(directory + gold).read()),
                )


DATASET = SelectableDataset(sys.modules[__name__], source=SOURCE, supports_full_pool=True, options=("members",))
