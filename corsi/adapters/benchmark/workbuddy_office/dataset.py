# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare and authenticate the complete Tencent Office v1.0 task tree."""

import io
import json
import tarfile
from collections import defaultdict
from pathlib import Path, PurePosixPath

from tomllib import loads as load_toml

from corsi.adapters.benchmark.pinned_data import digest, encode, fetch_sources
from corsi.substrate.configuration import text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

SOURCE = "wb-bench-office-v1.0"
ARCHIVE = SOURCE + ".tar.gz"
SHA256 = "89d4480b483ca2e0555ba96cc7d73c16c78802b17cd822044d5f7f27ab0558bf"
# Independent of manifest content: SHA-256 of the canonical path -> file SHA-256 map.
TREE_SHA256 = "6ff1386c35a9fef611b426096e2c26f2c9912965f82f85e6d0109c2cba9bf20a"
COUNTS = {"eval50": dict(train=0, val=0, test=50), "evolution": dict(train=30, val=10, test=10)}
# Largest remainder allocation of each 10-task holdout from the published 9/24/17 categories.
HOLDOUT = {"automation-workdir": 2, "data-file-ops": 5, "doc-ops": 3}
SAMPLING = {"archive", "mode", "seed", "counts", "task_ids"}


def definition():
    url = f"https://huggingface.co/datasets/tencent/workbuddy-bench/resolve/main/{ARCHIVE}"
    return dict(
        benchmark="workbuddy_office",
        revision=SOURCE,
        cache_key=SOURCE,
        files={ARCHIVE: dict(url=url, sha256=SHA256)},
        tree_sha256=TREE_SHA256,
        split_algorithm="category-sha256-v1",
    )


def _extract(payload, root, cancelled):
    if digest(payload) != SHA256:
        raise ValueError("Office archive checksum mismatch")
    seen = set()
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        for member in archive:
            if cancelled():
                raise InterruptedError("Office preparation cancelled")
            path = PurePosixPath(member.name)
            safe = path.is_relative_to(SOURCE) and ".." not in path.parts and not set("\\:").intersection(member.name)
            if not safe or not (member.isdir() or member.isfile()) or path in seen:
                raise ValueError(f"Unsafe or duplicate Office archive entry: {member.name}")
            seen.add(path)
            target = root / path.relative_to(SOURCE)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(archive.extractfile(member).read())


def _resources(root):
    files = {}
    if root.is_symlink() or not root.is_dir():
        raise ValueError("Invalid Office resource directory")
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError("Invalid Office resource type")
        if path.is_file():
            name = path.relative_to(root).as_posix()
            files[name] = digest(read_regular(root, name))
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":")).encode()
    if digest(canonical) != TREE_SHA256:
        raise ValueError("Office resource checksum mismatch")
    return files


def _counts(mode, task_ids):
    if task_ids is None:
        return COUNTS[mode].copy()
    if mode != "eval50" or not isinstance(task_ids, list) or not 1 <= len(task_ids) <= 50:
        raise ValueError("Office task_ids requires a nonempty list of up to 50 IDs in eval50 mode")
    if any(not isinstance(key, str) or not key.strip() or key.strip() != key for key in task_ids):
        raise ValueError("Office task_ids must contain nonempty task IDs")
    if len(set(task_ids)) != len(task_ids):
        raise ValueError("Duplicate Office task_ids")
    return dict(train=0, val=0, test=len(task_ids))


def _selection(root, mode, seed, task_ids=None):
    if not isinstance(mode, str) or mode not in COUNTS or type(seed) is not int:
        raise ValueError("Invalid Office mode or seed")
    counts = _counts(mode, task_ids)
    files = _resources(root)
    groups = defaultdict(list)
    tasks = {}
    for directory in sorted((root / "tasks").iterdir()):
        metadata = load_toml(read_regular(directory, "task.toml").decode())["metadata"]
        key = metadata["source_case"]
        if key != directory.name or key in tasks:
            raise ValueError("Duplicate or inconsistent Office task ID")
        category = metadata["category"]
        groups[category].append(key)
        resources = {k: v for k, v in files.items() if k.startswith(f"tasks/{key}/")}
        tasks[key] = dict(category=category, sha256=digest(encode(resources)))
    if len(tasks) != 50 or groups.keys() != HOLDOUT.keys():
        raise ValueError("Invalid Office task population")
    members = dict(train=[], val=[], test=[])
    if mode == "eval50":
        if task_ids and not set(task_ids).issubset(tasks):
            raise ValueError("Unknown Office task_ids")
        members["test"] = list(task_ids) if task_ids else sorted(tasks)
    else:
        for category, size in HOLDOUT.items():
            ordered = sorted(groups[category], key=lambda key: digest(f"{seed}:{key}".encode()))
            train_start = 2 * size
            members["test"].extend(ordered[:size])
            members["val"].extend(ordered[size:train_start])
            members["train"].extend(ordered[train_start:])
    return dict(
        schema_version=1,
        source=definition(),
        mode=mode,
        seed=seed,
        counts=counts,
        **({"task_ids": task_ids} if task_ids else {}),
        tasks=tasks,
        members=members,
    )


def verified_tasks(manifest):
    """Authenticate all private and public resources before yielding even the first task."""
    path = Path(manifest)
    saved = load_json_strict(read_regular(path.parent, path.name))
    if not isinstance(saved, dict):
        raise ValueError("Invalid Office manifest")
    root = path.parent / SOURCE
    expected = _selection(root, saved.get("mode"), saved.get("seed"), saved.get("task_ids"))
    if encode(saved) != encode(expected):
        raise ValueError("Office manifest changed")
    for split, keys in expected["members"].items():
        for key in keys:
            yield split, key, root / "tasks" / key


class OfficeDataset:
    def __init__(self, *, composite=False):
        self.composite = composite

    @staticmethod
    def resolve_input_paths(config, base_dir):
        for key in ("archive", "manifest"):
            if key in config:
                config[key] = str((Path(base_dir) / text(config[key], key)).absolute())

    @staticmethod
    def recipe_config(config):
        if "manifest" not in config or SAMPLING.intersection(config):
            raise ValueError("Office Recipe requires a manifest without sampling options")
        text(config.get("image"), "image")
        text(config["manifest"], "manifest")
        return config.copy()

    def experiment_config(self, config):
        options = {key: val for key, val in config.items() if key not in SAMPLING}
        options.setdefault("manifest", "dataset/manifest.json")
        return self.recipe_config(options)

    def validate_sampling(self, config):
        return self.validate_sampling_at(config, base_dir=Path.cwd())

    def validate_sampling_at(self, config, *, base_dir):
        if "manifest" in config:
            return False
        from .benchmark import CompositeOffice, RuleOffice

        benchmark = CompositeOffice if self.composite else RuleOffice
        benchmark.resolve_config(self.experiment_config(config), base_dir=base_dir)
        mode = config.setdefault("mode", "eval50")
        if not isinstance(mode, str) or mode not in COUNTS or type(config.setdefault("seed", 0)) is not int:
            raise ValueError("Expected Office mode eval50 or evolution and integer seed")
        if "task_ids" in config and config["task_ids"] is None:
            raise ValueError("Expected Office task_ids list")
        counts = _counts(mode, config.get("task_ids"))
        if encode(config.setdefault("counts", counts)) != encode(counts):
            raise ValueError("Office counts must match the selected mode")
        return True

    @staticmethod
    def validate_run_splits(config, *, evaluation_only, strategy):
        if config.get("mode") == "eval50" and not evaluation_only:
            raise ValueError("Office eval50 requires evaluation-only (loop.max_attempts=0)")
        return False

    def plan_dataset(self, config, context):
        if not self.validate_sampling_at(config, base_dir=context["base_dir"]):
            return None
        inputs = []
        source = definition()
        if "archive" in config:
            self.resolve_input_paths(config, context["base_dir"])
            inputs.append(dict(path=config["archive"], sha256=SHA256))
            source.update(kind="local_archive", files={})
        return dict(
            data=source,
            options={key: config[key] for key in ("mode", "seed", "task_ids") if key in config},
            input_resources=inputs,
            generated_resources=[dict(field="manifest", path="dataset/manifest.json", kind="file")],
        )

    @staticmethod
    def materialize_dataset(plan, context):
        cancelled = context["cancelled"]
        if plan["input_resources"]:
            path = Path(plan["input_resources"][0]["path"])
        else:
            cache = fetch_sources(definition(), context["cache"], offline=context["offline"], cancelled=cancelled)
            path = cache / ARCHIVE
        payload = read_regular(path.parent, path.name)
        destination = context["root"] / "dataset"
        destination.mkdir(parents=True, exist_ok=False)
        root = destination / SOURCE
        _extract(payload, root, cancelled)
        manifest = _selection(root, **plan["options"])
        (destination / "manifest.json").write_bytes(encode(manifest))
        return manifest


DATASET = OfficeDataset()
COMPOSITE_DATASET = OfficeDataset(composite=True)
