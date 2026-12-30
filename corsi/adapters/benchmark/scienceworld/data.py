# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Freeze and sample the official contiguous Train, Dev and Test variation ranges."""

import os
from pathlib import Path

from corsi.adapters.benchmark.pinned_data import digest, encode, full_pool
from corsi.contracts.benchmark import Task
from corsi.substrate.configuration import ConfigurationError, fields, integer, text

from .simulator import JAR_SHA, LIMIT, SDK_SHA, VERSIONS

SPLITS = ("train", "val", "test")
# Checked against all three official variation lists at prepare time, including their order.
CATALOG = {
    "boil": [14, 7, 9],
    "change-the-state-of-matter-of": [14, 7, 9],
    "chemistry-mix": [16, 8, 8],
    "chemistry-mix-paint-secondary-color": [18, 9, 9],
    "chemistry-mix-paint-tertiary-color": [18, 9, 9],
    "find-animal": [150, 75, 75],
    "find-living-thing": [150, 75, 75],
    "find-non-living-thing": [150, 75, 75],
    "find-plant": [150, 75, 75],
    "freeze": [14, 7, 9],
    "grow-fruit": [62, 31, 33],
    "grow-plant": [62, 31, 33],
    "identify-life-stages-1": [6, 3, 5],
    "identify-life-stages-2": [4, 2, 4],
    "inclined-plane-determine-angle": [84, 42, 42],
    "inclined-plane-friction-named-surfaces": [692, 346, 348],
    "inclined-plane-friction-unnamed-surfaces": [80, 40, 42],
    "lifespan-longest-lived": [62, 31, 32],
    "lifespan-longest-lived-then-shortest-lived": [62, 31, 32],
    "lifespan-shortest-lived": [62, 31, 32],
    "measure-melting-point-known-substance": [218, 109, 109],
    "measure-melting-point-unknown-substance": [150, 75, 75],
    "melt": [14, 7, 9],
    "mendelian-genetics-known-plant": [60, 30, 30],
    "mendelian-genetics-unknown-plant": [240, 120, 120],
    "power-component": [10, 5, 5],
    "power-component-renewable-vs-nonrenewable-energy": [10, 5, 5],
    "test-conductivity": [450, 225, 225],
    "test-conductivity-of-unknown-substances": [300, 150, 150],
    "use-thermometer": [270, 135, 135],
}
PROTOCOL = dict(
    versions=VERSIONS, jar_sha256=JAR_SHA, sdk_sha256=SDK_SHA, catalog_sha256=digest(encode(CATALOG)),
    simplifications="", env_step_limit=LIMIT, action_limit=LIMIT, grading="final-score-clipped-at-zero-v1",
    receipt="replay-sha256-v1",
)
PROMPT = (
    "Complete the ScienceWorld experiment by calling scienceworld_step with one text action at a time. "
    "Observe the result before acting again. You may look around, open a door, go to a room, "
    "examine, take, move or focus on an object. Up to 100 actions, including invalid commands. "
    "Stop when done. The simulator grades your actions, not your final message."
)


def resolve_input_paths(config, base_dir):
    key = "scienceworld_python"
    if key in config:
        # Resolving a venv symlink would silently switch Python environments.
        config[key] = os.path.abspath(Path(base_dir or Path.cwd()) / text(config.get(key), key))
    return config


def resolve_config(config, *, base_dir):
    options = fields(
        config,
        dict(families=sorted(CATALOG), counts=dict(train=2, val=1, test=1), seed=42),
        required=("scienceworld_python",),
    )
    integer(options.get("seed"), "seed")
    families = options.get("families")
    if not isinstance(families, list) or not families or any(not isinstance(name, str) for name in families):
        raise ConfigurationError("families", "Expected ScienceWorld task family names")
    if len(families) != len(set(families)) or set(families) - CATALOG.keys():
        raise ConfigurationError("families", "Expected distinct official ScienceWorld task families")
    options["families"] = sorted(families)
    counts = fields(options.get("counts"), {}, required=SPLITS)
    if not full_pool(counts):
        for index, split in enumerate(SPLITS):
            count = integer(counts.get(split), "counts." + split, 1)
            if count > sum(sizes[index] for name, sizes in CATALOG.items() if name in families):
                raise ConfigurationError("counts." + split, "Insufficient official ScienceWorld variations")
    return resolve_input_paths(options, base_dir)


def selection(config):
    pools = {split: [] for split in SPLITS}
    for name, sizes in CATALOG.items():
        if name not in config.get("families"):
            continue
        start = 0
        for split, size in zip(SPLITS, sizes, strict=True):
            pools.get(split).extend(dict(family=name, variation=i) for i in range(start, start + size))
            start += size
    counts = config.get("counts")
    seed = config.get("seed")
    for split, games in pools.items():
        games.sort(key=lambda game, split=split: digest(encode([seed, split, game])))
        if not full_pool(counts):
            del games[counts.get(split):]
    return dict(protocol=PROTOCOL, seed=seed, families=config.get("families"), counts=counts, members=pools)


def make_task(split, game):
    key = digest(encode(game))
    content = digest(encode([PROTOCOL, PROMPT, split, game]))
    return Task("sw-" + key, content, split, {"prompt": PROMPT}, execution_input={"environment": game})


def identity(task, snapshot_id):
    return dict(
        snapshot_id=snapshot_id, task_id=task.task_id, content_id=task.content_id,
        split=task.split, repetition=task.repetition,
    )
