# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Freeze the published game order and only the three TextWorld input fields."""

import base64
import io
import os
import re
import sys
from pathlib import Path
from zipfile import ZipFile

from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.task_selection import validate_members
from corsi.substrate.configuration import fields, integer, text
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.storage._archive_storage import read_regular

VERSION = "json_2.1.1"
REVISION = "a192a6fb0ac343babb1d2a00226b0cef550aa2a9"
ARCHIVE_SHA = "5df77ea759f2211a4106082839ddbbb790f1ba4e7d097ed732cf453f72aa36cf"
PINS_SHA = "e33f5a78fe6c7c438a426fc6cfe2debf909effc48047814f46938ec770a32d4f"
SPLITS = {"train": ("train", 39), "val": ("valid_seen", 18), "test": ("valid_unseen", 134)}
COUNTS = {s: count for s, (_, count) in SPLITS.items()}
SMOKE_COUNTS = dict(train=2, val=1, test=1)
# Canonical index of solvable train / valid_seen games outside the published subset.
EXTRA_SHA = "2704c0fc389b15660847f8f4ff93870f0ff0aca04a53c3ee361203abd2ad1b5c"
MANIFEST = "dataset/manifest.json"


def pins():
    payload = Path(__file__).with_name("pins.txt").read_bytes()
    if digest(payload) != PINS_SHA:
        raise ValueError("ALFWorld published selection changed")
    return [tuple(row.split()) for row in payload.decode().splitlines()]


def game_payload(game):
    return encode({k: game[k] for k in ("grammar", "pddl_domain", "pddl_problem")})


def native_id(split, sha):
    # Preserve all 256 bits while keeping the full game list within the Experiment YAML limit.
    suffix = base64.urlsafe_b64encode(bytes.fromhex(sha)).decode("ascii").rstrip("=")
    return f"{split}:{suffix}"


def native_sha(name):
    return base64.urlsafe_b64decode(name.split(":")[1] + "=").hex()


def extra_pins(archive, cancelled):
    published = {path for _, path, _ in pins()}
    extra = []
    for path in sorted(archive.namelist()):
        if cancelled():
            raise InterruptedError("ALFWorld preparation cancelled")
        if not path.startswith((f"{VERSION}/train/", f"{VERSION}/valid_seen/")) or not path.endswith("/game.tw-pddl"):
            continue
        path_hash = digest(path.encode())
        if path_hash in published:
            continue
        game = load_json_strict(archive.read(path))
        if game.get("solvable") is True:
            sha = digest(game_payload(game))
            split = "train" if path.split("/")[1] == "train" else "val"
            extra.append([native_id(split, sha), path_hash, sha])
    if digest(encode(extra)) != EXTRA_SHA:
        raise ValueError("ALFWorld native game index changed")
    return extra


def check_counts(counts, members=None):
    if members is not None:
        validate_members(members, counts)
        published = {name for name, _, _ in pins()}
        for split, names in members.items():
            for name in names:
                if not name.startswith(split + ":"):
                    raise ValueError("ALFWorld task in wrong split")
                if name not in published and not re.fullmatch(r"(train|val):[A-Za-z0-9_-]{43}", name):
                    raise ValueError("Unknown ALFWorld task")
    elif counts not in (COUNTS, SMOKE_COUNTS) or any(type(n) is not int for n in counts.values()):
        raise ValueError("ALFWorld requires fixed train/val/test counts 39/18/134 or smoke 2/1/1")
    return counts


def needs_index(members):
    return bool(members) and any(len(name.split(":")[1]) == 43 for ids in members.values() for name in ids)


def selected_pins(counts, members=None, extra=()):
    check_counts(counts, members)
    if members is None:
        return [row for row in pins() if int(row[0].split(":")[1]) < counts[row[0].split(":")[0]]]
    index = {row[0]: row for row in [*pins(), *extra]}
    try:
        return [index[name] for split in SPLITS for name in members[split]]
    except KeyError as error:
        raise ValueError("Unknown ALFWorld native game ID") from error


def manifest(counts=COUNTS, members=None, extra=()):
    return dict(
        schema_version=1 if members is None else 2,
        version=VERSION,
        revision=REVISION,
        games=[dict(id=name, sha256=sha) for name, _, sha in selected_pins(counts, members, extra)],
    )


def verified_games(path, counts=COUNTS, members=None):
    path = Path(path)
    actual = load_json_strict(read_regular(path.parent, path.name))
    check_counts(counts, members)
    extra = []
    if needs_index(members):
        payload = read_regular(path.parent, "games/native.json")
        if digest(payload) != EXTRA_SHA:
            raise ValueError("ALFWorld native game index changed")
        extra = load_json_strict(payload)
    if encode(actual) != encode(manifest(counts, members, extra)):
        raise ValueError("ALFWorld requires the exact ordered release manifest")
    for name, _, sha in selected_pins(counts, members, extra):
        payload = read_regular(path.parent, f"games/{sha}.json")
        if digest(payload) != sha:
            raise ValueError(f"ALFWorld prepared game changed: {name}")
        yield name, payload


def selection_options(config):
    if "members" not in config:
        return {}
    if config["members"] is None:
        raise ValueError("ALFWorld members must be explicit ID lists")
    return dict(members=config["members"])


def resolve_paths(config, base_dir):
    for key in ("manifest", "archive", "alfworld_python"):
        if key in config:
            # Keep the venv interpreter symlink intact.
            config[key] = os.path.abspath(Path(base_dir or Path.cwd()) / text(config[key], key))
    return config


class ALFWorldData:
    source = "local_alfworld"
    resolve_input_paths = staticmethod(resolve_paths)

    @staticmethod
    def validate_sampling(config):
        sampled = "manifest" not in config
        key = "archive" if sampled else "manifest"
        options = fields(
            config,
            {"alfworld_python": sys.executable, "counts": COUNTS, **selection_options(config)},
            required=(key, "counts", "seed") if sampled else (key,),
        )
        if sampled:
            integer(options["seed"], "seed")
        check_counts(options["counts"], options.get("members"))
        text(config[key], key)
        return sampled

    @staticmethod
    def experiment_config(config):
        return dict(
            manifest=config.get("manifest", MANIFEST),
            alfworld_python=config.get("alfworld_python", sys.executable),
            counts=config.get("counts", COUNTS),
            **selection_options(config),
        )

    @staticmethod
    def plan_dataset(config, context):
        if not ALFWorldData.validate_sampling(config):
            return None
        archive = text(config["archive"], "archive")
        return dict(
            data=dict(
                kind="local_alfworld",
                version=VERSION,
                revision=REVISION,
                files={},
                selection=PINS_SHA,
                counts=config["counts"],
                **selection_options(config),
            ),
            input_resources=[dict(path=archive, sha256=ARCHIVE_SHA)],
            generated_resources=[
                dict(field="manifest", path=MANIFEST, kind="file"),
                dict(field="games", path="dataset/games", kind="directory"),
            ],
        )

    @staticmethod
    def materialize_dataset(plan, context):
        path = Path(plan["input_resources"][0]["path"])
        members = plan["data"].get("members")
        counts = check_counts(plan["data"]["counts"], members)
        source = read_regular(path.parent, path.name)
        if digest(source) != ARCHIVE_SHA:
            raise ValueError("ALFWorld official game archive changed")
        root = Path(context["root"]) / "dataset"
        (root / "games").mkdir(parents=True, exist_ok=True)
        with ZipFile(io.BytesIO(source)) as archive:
            index = {digest(path.encode()): path for path in archive.namelist()}
            extra = []
            if needs_index(members):
                extra = extra_pins(archive, context["cancelled"])
                (root / "games/native.json").write_bytes(encode(extra))
            for name, path_hash, sha in selected_pins(counts, members, extra):
                if context["cancelled"]():
                    raise InterruptedError("ALFWorld preparation cancelled")
                gamefile = index.get(path_hash, "")
                native = SPLITS[name.split(":")[0]][0]
                if not gamefile.startswith(f"{VERSION}/{native}/") or not gamefile.endswith("/game.tw-pddl"):
                    raise ValueError(f"Missing published ALFWorld game: {name}")
                game = load_json_strict(archive.read(gamefile))
                # Never materialize walkthroughs or expert policies.
                payload = game_payload(game)
                if game.get("solvable") is not True or digest(payload) != sha:
                    raise ValueError(f"Invalid ALFWorld game: {name}")
                (root / "games" / f"{sha}.json").write_bytes(payload)
        (root / "manifest.json").write_bytes(encode(manifest(counts, members, extra)))


DATASET = ALFWorldData()
