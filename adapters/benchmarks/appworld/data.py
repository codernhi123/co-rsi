# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Select official AppWorld pools and pin every runtime input before preparation."""

import hashlib
import os
import random
import re
from pathlib import Path

from corsi.adapters.benchmarks.pinned_data import digest, encode
from corsi.substrate.configuration import fields, integer, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

VERSION = "0.1.3.post1"
SPLITS = {"train": "train", "val": "dev", "test": "test_normal"}
MANIFEST = "dataset/manifest.json"


def task_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z0-9]+_[1-9][0-9]*", value):
        raise ValueError("Invalid AppWorld task ID")
    return value


def read(path):
    path = Path(path)
    return read_regular(path.parent, path.name)


def files(root):
    root = Path(root)
    if root.is_symlink() or getattr(root, "is_junction", lambda: False)():
        raise ValueError("AppWorld data links are unsupported")
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
            raise ValueError("AppWorld data links are unsupported")
        if path.is_file():
            yield path.relative_to(root).as_posix(), path


def checksum(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def validate_manifest(value):
    if not isinstance(value, dict) or value.keys() != {"schema_version", "version", "members", "files"}:
        raise ValueError("Invalid AppWorld manifest")
    if value["schema_version"] != 1 or value["version"] != VERSION:
        raise ValueError("Unsupported AppWorld data or evaluator version")
    members = value["members"]
    if not isinstance(members, dict) or members.keys() != SPLITS.keys():
        raise ValueError("AppWorld requires train/val/test members")
    seen, groups = set(), {}
    for split, ids in members.items():
        if not isinstance(ids, list):
            raise ValueError("AppWorld members must be lists")
        for name in ids:
            task_id(name)
            group = name.split("_")[0]
            if name in seen or groups.get(group, split) != split:
                raise ValueError("Duplicate AppWorld task or scenario across splits")
            seen.add(name)
            groups[group] = split
    if not seen or not isinstance(value["files"], dict) or not value["files"]:
        raise ValueError("AppWorld requires tasks and pinned data files")
    for name, sha in value["files"].items():
        parts = name.split("/")
        if any(part in ("", ".", "..") for part in parts) or "\\" in name or ":" in name:
            raise ValueError("Invalid AppWorld data path")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("Invalid AppWorld data digest")
    return value


def verified_manifest(path):
    manifest = validate_manifest(load_json_strict(read(path)))
    root = Path(path).parent / "data"
    actual = {name: checksum(file) for name, file in files(root)}
    if actual != manifest["files"]:
        raise ValueError("AppWorld data files changed from the pinned manifest")
    return manifest, root


ENV_KEYS = (
    "appworld_python",
    "max_interactions",
    "max_api_calls_per_interaction",
    "code_timeout",
    "tool_output_chars",
)


class AppWorldData:
    source = "local_appworld"

    @staticmethod
    def resolve_input_paths(config, base_dir):
        for key in ("root", "manifest", "appworld_python"):
            if key in config:
                path = Path(base_dir) / text(config[key], key)
                config[key] = os.path.abspath(path) if key == "appworld_python" else str(path.resolve())

    @staticmethod
    def recipe_config(config):
        return fields(config, {k: config[k] for k in ENV_KEYS if k in config}, required=("manifest",))

    @staticmethod
    def validate_sampling(config):
        if "manifest" in config and set(config) <= {"manifest", *ENV_KEYS}:
            return False
        defaults = {
            "test_dataset": "test_normal",
            "appworld_python": None,
            "max_interactions": None,
            "max_api_calls_per_interaction": None,
            "code_timeout": None,
            "tool_output_chars": None,
        }
        options = fields(config, defaults, required=("root", "counts", "seed"))
        text(options["root"], "root")
        integer(options["seed"], "seed")
        for name in ("max_interactions", "max_api_calls_per_interaction", "code_timeout", "tool_output_chars"):
            if options[name] is not None:
                integer(options[name], name, 1)
        counts = options["counts"]
        if not isinstance(counts, dict) or counts.keys() != SPLITS.keys():
            raise ValueError("AppWorld requires train/val/test counts")
        for split, count in counts.items():
            integer(count, split, 0)
        if not sum(counts.values()) or options["test_dataset"] not in ("test_normal", "test_challenge"):
            raise ValueError("Invalid AppWorld counts or Test dataset")
        return True

    @staticmethod
    def experiment_config(config):
        return dict(
            manifest=config["manifest"] if "manifest" in config else MANIFEST,
            **{k: config[k] for k in ENV_KEYS if k in config},
        )

    @staticmethod
    def plan_dataset(config, context):
        if "manifest" in config and set(config) <= {"manifest", *ENV_KEYS}:
            return None
        AppWorldData.validate_sampling(config)
        root = Path(config["root"]) / "data"
        members, inputs = {}, {}
        for split, native in SPLITS.items():
            count = config["counts"][split]
            if not count:
                members[split] = []
                continue
            if split == "test":
                native = config.get("test_dataset", native)
            name = f"datasets/{native}.txt"
            payload = read(root / name)
            inputs[name] = dict(path=str(root / name), sha256=digest(payload))
            pool = [task_id(line.strip().split(":")[0]) for line in payload.decode().splitlines() if line.strip()]
            if len(set(pool)) != len(pool) or count > len(pool):
                raise ValueError("Invalid AppWorld pool or requested count exceeds pool size")
            indices = sorted(random.Random(config["seed"]).sample(range(len(pool)), count))
            members[split] = [pool[index] for index in indices]
        selected = {name for ids in members.values() for name in ids}
        pinned = {}
        for name, path in files(root):
            if context["cancelled"]():
                raise InterruptedError("AppWorld preparation cancelled")
            parts = name.split("/")
            if parts[0] == "datasets" or (parts[0] == "tasks" and parts[1] not in selected):
                continue
            sha = checksum(path)
            pinned[name] = sha
            inputs[name] = dict(path=str(path), sha256=sha)
        manifest = validate_manifest(dict(schema_version=1, version=VERSION, members=members, files=pinned))
        for name in selected:
            if f"tasks/{name}/specs.json" not in pinned:
                raise ValueError(f"AppWorld task is missing: {name}")
        return dict(
            data=dict(kind="local_appworld", version=VERSION, files={}, members=members),
            input_resources=list(inputs.values()),
            root=str(root),
            manifest=manifest,
            generated_resources=[
                dict(field="manifest", path=MANIFEST, kind="file"),
                dict(field="data", path="dataset/data", kind="directory"),
            ],
        )

    @staticmethod
    def materialize_dataset(plan, context):
        destination = Path(context["root"]) / "dataset"
        for name, sha in plan["manifest"]["files"].items():
            if context["cancelled"]():
                raise InterruptedError("AppWorld preparation cancelled")
            payload = read(Path(plan["root"]) / name)
            if digest(payload) != sha:
                raise ValueError("AppWorld source changed after planning")
            target = destination / "data" / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(payload)
        (destination / "manifest.json").write_bytes(encode(plan["manifest"]))


DATASET = AppWorldData()
