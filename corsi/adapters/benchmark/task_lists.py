# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare reproducible, offline ID lists for the three single-Skill Experiment templates."""

import argparse
import csv
import io
import math
import sys
import tarfile
from collections import defaultdict
from pathlib import Path
from zipfile import ZipFile

import yaml

from corsi.adapters.benchmark.alfworld import data as games
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.polyglot import data as poly
from corsi.adapters.benchmark.spreadsheetbench import data as sheet
from corsi.adapters.benchmark.task_selection import SPLITS, selection_hash, validate_members
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular


def sheet_catalog(cache):
    raw = sheet.sources(cache, offline=True)
    with tarfile.open(raw / sheet.ARCHIVE) as archive:
        rows = load_json_strict(archive.extractfile(f"{sheet.SOURCE}/dataset.json").read())
    kinds = {str(row["id"]): row["instruction_type"] for row in rows}
    return sheet.selection(sheet.SIZES, 42)["members"], kinds, sheet.REVISION


def poly_catalog(cache):
    raw = poly.sources(cache, offline=True)
    manifest, _, _ = poly.build(raw, counts=poly.COUNTS, seed=42)
    pools = manifest["members"]
    kinds = {}
    for ids in pools.values():
        kinds.update({key: key.split("__")[0] for key in ids})
    return pools, kinds, poly.AIDER


def game_catalog(path, native):
    blob = read_regular(path.parent, path.name)
    if digest(blob) != games.ARCHIVE_SHA:
        raise ValueError("ALFWorld official game archive changed")
    pools = {split: [] for split in SPLITS}
    kinds = {}
    with ZipFile(io.BytesIO(blob)) as archive:
        paths = {digest(name.encode()): name for name in archive.namelist()}
        rows = games.pins()
        if native:
            rows.extend(games.extra_pins(archive, lambda: False))
        for key, path_hash, _ in rows:
            pools.setdefault(key.split(":")[0], []).append(key)
            path_entry = paths.get(path_hash)
            if path_entry is None:
                raise KeyError(path_hash)
            kinds[key] = path_entry.split("/")[2].split("-")[0]
    return pools, kinds, games.ARCHIVE_SHA


def read_ids(path):
    if path.suffix.lower() == ".json":
        return load_json_strict(path.read_bytes())
    if path.suffix.lower() != ".csv":
        raise ValueError("Expected JSON or CSV task IDs")
    ids = {split: [] for split in SPLITS}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.reader(stream, strict=True)
        if next(rows, None) != ["split", "id"]:
            raise ValueError("CSV header must be split,id")
        for row in rows:
            if len(row) != 2 or row[0] not in ids:
                raise ValueError("Expected split,id CSV rows")
            ids[row[0]].append(row[1])
    return ids


def sizes(members):
    if not isinstance(members, dict) or any(not isinstance(v, list) for v in members.values()):
        raise ValueError("Expected an object of task ID lists")
    return {split: len(ids) for split, ids in members.items()}


def sample(ids, count, seed, split, strata):
    if not 0 < count <= len(ids):
        raise ValueError(f"Requested {count} {split} tasks from {len(ids)} eligible tasks")
    if count == len(ids):
        return ids
    ordered = sorted(ids, key=lambda key: digest(f"{seed}:{split}:{key}".encode()))
    if not strata:
        return ordered[:count]
    groups = defaultdict(list)
    for key in ordered:
        groups[strata[key]].append(key)
    # Proportional allocation by largest remainder, deterministic tie breaking.
    quotas = {key: len(group) * count // len(ids) for key, group in groups.items()}
    ranking = sorted(groups, key=lambda k: (-(len(groups[k]) * count % len(ids)), k))
    remainder = count - sum(quotas.values())
    for k in ranking[:remainder]:
        quotas[k] += 1
    selected = set()
    for k, group in groups.items():
        selected.update(group[: quotas[k]])
    return [key for key in ordered if key in selected]


def filtered(pools, kinds, args):
    if args.categories and set(args.categories) - set(kinds.values()):
        raise ValueError("Unknown task categories")
    if args.exercises and set(args.exercises) - {key.partition("__")[2] for key in kinds}:
        raise ValueError("Unknown exercise names")
    eligible = {}
    reserved = set()
    # Preserve the small development set. Exclude later siblings, never move held-out tasks.
    for split in SPLITS:
        group = []
        for key in pools[split]:
            slug = key.partition("__")[2]
            if args.categories and kinds[key] not in args.categories:
                continue
            if args.exercises and slug not in args.exercises:
                continue
            if args.group_exercises and slug in reserved:
                continue
            group.append(key)
        eligible[split] = group
        reserved.update(key.partition("__")[2] for key in group)
    return eligible


def choose(pools, kinds, args):
    if args.ids:
        if any((args.categories, args.exercises, args.stratify, args.group_exercises)):
            raise ValueError("Imported lists cannot be combined with filters")
        ids = read_ids(args.ids)
        return validate_members(ids, sizes(ids), pools)
    if args.fractions and not all(0 < n <= 1 for n in args.fractions):
        raise ValueError("Per-split fractions must be in (0, 1]")
    eligible = filtered(pools, kinds, args)
    members = {}
    for i, split in enumerate(SPLITS):
        ids = eligible[split]
        count = args.counts[i] if args.counts else len(ids)
        if args.fractions:
            count = math.ceil(len(ids) * args.fractions[i])
        members[split] = sample(ids, count, args.seed, split, kinds if args.stratify else None)
    return validate_members(members, sizes(members), pools)


def catalog(name, config, args):
    if name != "polyglot" and (args.group_exercises or args.exercises):
        raise ValueError("Exercise filters require Polyglot")
    if name == "alfworld":
        games.resolve_paths(config, args.config.resolve().parent)
        return game_catalog(Path(config["archive"]), args.preset == "native")
    if args.cache is None:
        raise ValueError("Supply --cache for the offline dataset cache")
    if name == "spreadsheetbench":
        return sheet_catalog(args.cache)
    return poly_catalog(args.cache)


def reference_lists(args, pools):
    """Archive source roles separately from the disjoint splits used for evolution."""
    if args.preset == "dgm":
        raw = poly.sources(args.cache, offline=True)
        return {group: load_json_strict(read_regular(raw, group + ".json")) for group in ("small", "medium")}
    if args.preset == "skilladam":
        return dict(optimization=pools["train"] + pools["val"], test=pools["test"])
    if args.preset == "native":
        return None
    return pools


def provenance(name, preset):
    """Record the disjoint pool independently of any paper comparison."""
    if name == "alfworld" and preset == "native":
        return dict(
            list_source="alfworld/alfworld@0.4.2:train,valid_seen,valid_unseen",
            list_revision=games.ARCHIVE_SHA,
            published_id_revision=games.REVISION,
            reference_source=None,
            reference_method=None,
        )
    if name == "polyglot":
        revision = poly.DGM
        source = f"https://github.com/jennyzzt/dgm/tree/{revision}/polyglot/subsets"
    else:
        revision = games.REVISION if name == "alfworld" else sheet.definition()["split_revision"]
        folder = "alfworld_path_split" if name == "alfworld" else "spreadsheetbench_id_split"
        source = f"https://github.com/microsoft/SkillOpt/tree/{revision}/data/{folder}"

    reference, method = source, "published"
    if preset == "skilladam":
        commit = "b6c9640f7a9e0d5e3a500c25bc4e6369eeca78f1"
        profiles = f"https://github.com/ruc-datalab/SkillAdam/blob/{commit}/skilladam/data/profiles"
        reference = f"{profiles}/{name}_main_results.json"
        method = "merge_train_val"
    elif preset == "native":
        reference, method = None, None
    return dict(list_source=source, list_revision=revision, reference_source=reference, reference_method=method)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Original single-Skill Experiment template")
    parser.add_argument("--output", type=Path, required=True, help="New directory")
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--preset", choices=["skillopt", "skilladam", "dgm", "native"])
    parser.add_argument("--seed", type=int, default=42)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--ids", type=Path)
    mode.add_argument("--counts", nargs=3, type=int)
    mode.add_argument("--fractions", nargs=3, type=float)
    parser.add_argument("--categories", nargs="+")
    parser.add_argument("--exercises", nargs="+")
    parser.add_argument("--group-exercises", action="store_true")
    parser.add_argument("--stratify", action="store_true")
    args = parser.parse_args(argv)
    template = yaml.safe_load(args.config.read_text(encoding="utf-8"))
    target = template.get("target")
    seed_value = target.get("seed") if isinstance(target, dict) else None
    if isinstance(seed_value, str) and seed_value.strip():
        seed_path = Path(seed_value)
        if not seed_path.is_absolute():
            target["seed"] = str((args.config.resolve().parent / seed_path).resolve())
    name = template["evaluation"]["benchmark"]["use"]
    presets = {
        "spreadsheetbench": ("skillopt", "skilladam", "native"),
        "alfworld": ("skillopt", "skilladam", "native"),
        "polyglot": ("dgm", "native"),
    }
    if name not in presets:
        raise ValueError("Unsupported benchmark")
    args.preset = args.preset or presets[name][0]
    config = template["evaluation"]["benchmark"]["config"]
    if args.preset not in presets[name] or "manifest" in config or "members" in config:
        raise ValueError("Use a compatible preset and the original sampling template")
    pools, kinds, revision = catalog(name, config, args)
    reference = reference_lists(args, pools)
    members = choose(pools, kinds, args)
    counts = sizes(members)
    config.update(counts=counts, members=members, seed=args.seed)
    # Schedule two rollout batches, including for singleton selections.
    epochs = 2 if counts["train"] == 1 or name == "polyglot" else 1
    batch = counts["train"] if epochs == 2 else (counts["train"] + 1) // 2
    rollout = template["orchestrator"]["operators"]["rollout"]["config"]
    rollout.update(num_epochs=epochs, batch_size=batch, seed=args.seed)
    options = vars(args).copy()
    for key in ("cache", "config", "output", "ids"):
        del options[key]
    report = dict(
        benchmark=name,
        revision=revision,
        source={
            "alfworld": "alfworld/alfworld@0.4.2",
            "spreadsheetbench": "KAKA22/SpreadsheetBench",
            "polyglot": "Aider-AI/polyglot-benchmark",
        }[name],
        **provenance(name, args.preset),
        protocol="corsi-disjoint-v1",
        pools=sizes(pools),
        catalog_sha256=digest(encode(pools)),
        reference_counts=sizes(reference) if reference else None,
        reference_overlap=["python__dominoes"] if args.preset == "dgm" else [],
        excluded={key: len(pools[key]) - counts[key] for key in SPLITS},
        counts=counts,
        selection_sha256=selection_hash(counts, args.seed, members),
        options=options,
        imported=args.ids is not None,
    )
    output = args.output
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    (output / "experiment.yaml").write_text(yaml.safe_dump(template, sort_keys=False), encoding="utf-8")
    (output / "members.json").write_bytes(encode(members))
    if reference:
        (output / "reference.json").write_bytes(encode(reference))
    (output / "selection.json").write_bytes(encode(report))
    with (output / "members.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["split", "id"])
        for split in SPLITS:
            writer.writerows((split, key) for key in members[split])
    (output / "catalog.json").write_bytes(encode(dict(pools=pools, categories=kinds)))
    sys.stdout.buffer.write(encode(report) + b"\n")


if __name__ == "__main__":
    main()
