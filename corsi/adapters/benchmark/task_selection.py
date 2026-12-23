# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Explicit ordered task IDs for the three single-Skill experiments."""

from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.split_dataset import SplitDataset
from corsi.substrate.configuration import fields, text

SPLITS = ("train", "val", "test")


def validate_members(members, counts, pools=None):
    if not isinstance(members, dict) or set(members) != set(SPLITS):
        raise ValueError("Expected train, val and test ID lists")
    if not isinstance(counts, dict) or set(counts) != set(SPLITS):
        raise ValueError("Expected train, val and test counts")
    seen = set()
    for split in SPLITS:
        ids = members[split]
        if not isinstance(ids, list) or not ids:
            raise ValueError(f"Invalid {split} selection count")
        if type(counts[split]) is not int or len(ids) != counts[split]:
            raise ValueError(f"Invalid {split} selection count")
        allowed = set(pools[split]) if pools is not None else None
        for name in ids:
            if not isinstance(name, str) or not name or name in seen:
                raise ValueError("Invalid or duplicate task ID across splits")
            if allowed is not None and name not in allowed:
                raise ValueError(f"Unknown or misplaced {split} task ID")
            seen.add(name)
    return {split: members[split] for split in SPLITS}


def selection_hash(counts, seed, members):
    return digest(encode(dict(counts=counts, seed=seed, members=members)))


def bound_members(manifest, expected_hash):
    if expected_hash is None:
        return None
    actual = selection_hash(manifest.get("counts"), manifest.get("seed"), manifest.get("members"))
    if actual != expected_hash:
        raise ValueError("Task list does not match the frozen recipe")
    return validate_members(manifest.get("members"), manifest.get("counts"))


class SelectableDataset(SplitDataset):
    """Keep the ordered selection in the experiment and only its digest in the recipe."""

    def validate_sampling(self, config):
        sampling = super().validate_sampling(config)
        if sampling and "members" in config:
            validate_members(config["members"], config["counts"])
        return sampling

    @staticmethod
    def experiment_config(config):
        result = SplitDataset.experiment_config(config)
        if "members" in config:
            result["selection_sha256"] = selection_hash(config["counts"], config["seed"], config["members"])
        elif "selection_sha256" in config:
            result["selection_sha256"] = config["selection_sha256"]
        return result

    def recipe_config(self, config):
        if "selection_sha256" not in config:
            return super().recipe_config(config)
        options = config.copy()
        del options["selection_sha256"]
        return dict(super().recipe_config(options), **selection_options(config))


def selection_options(config):
    if "selection_sha256" not in config:
        return {}
    sha = config["selection_sha256"]
    if not isinstance(sha, str) or len(sha) != 64 or any(c not in "0123456789abcdef" for c in sha):
        raise ValueError("Expected a SHA-256 task list digest")
    return dict(selection_sha256=sha)


def resolve_manifest(config, base_dir):
    options = fields(config, selection_options(config), required=("manifest",))
    options["manifest"] = str((Path(base_dir) / text(options["manifest"], "manifest")).resolve())
    return options
