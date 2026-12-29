# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline list generation, disjoint splits and recipe-bound manifest checks."""

import json
from argparse import Namespace

import pytest
import yaml

from corsi.adapters.benchmark import task_lists as lists
from corsi.adapters.benchmark.binding import experiment_binding, resolve_reference
from corsi.adapters.benchmark.pinned_data import encode
from corsi.adapters.benchmark.spreadsheetbench import data as sheet
from corsi.adapters.benchmark.task_selection import bound_members, validate_members
from corsi.application.experiment import plan_experiment
from tests.support.paths import PROJECT

TEMPLATE = PROJECT / "examples/spreadsheetbench/tsi.yaml"


def small():
    return sheet.selection(dict(train=2, val=1, test=1), 42)["members"]


@pytest.mark.parametrize("invalid", [None, [], ["invalid"], ["x", "x"], [True, False], [1.0, 2]])
def test_bad_ids(invalid):
    ids = small()
    ids["train"] = invalid
    with pytest.raises(ValueError):
        validate_members(ids, dict(train=2, val=1, test=1), sheet.selection(sheet.SIZES, 42)["members"])


def test_wrong_split_and_duplicates():
    ids = small()
    counts = lists.sizes(ids)
    ids["train"][0] = ids["test"][0]
    with pytest.raises(ValueError, match="duplicate"):
        validate_members(ids, counts)
    ids = small()
    ids["val"], ids["test"] = ids["test"], ids["val"]
    with pytest.raises(ValueError, match="misplaced"):
        sheet.selection(counts, 42, ids)


def test_explicit_ids_bound_to_recipe(tmp_path):
    ids = small()
    opts = dict(counts=lists.sizes(ids), seed=42, members=ids)
    binding = experiment_binding(dict(use="spreadsheetbench", config=opts))
    cfg = resolve_reference(binding)["config"]
    expected = cfg["selection_sha256"]
    assert "members" not in cfg
    manifest = sheet.selection(**opts)
    assert bound_members(manifest, expected) == ids
    file = tmp_path / "manifest.json"
    file.write_bytes(encode(manifest))
    with pytest.raises(ValueError, match="selection changed"):
        sheet.verified(file)
    manifest["members"]["train"].reverse()
    file.write_bytes(encode(manifest))
    with pytest.raises(ValueError, match="frozen recipe"):
        sheet.verified(file, selection_sha256=expected)


def test_stratification_and_bounds():
    ids = [str(i) for i in range(10)]
    strata = {key: "a" if int(key) < 6 else "b" for key in ids}
    sample = lists.sample(ids, 5, 42, "train", strata)
    assert sample == lists.sample(ids, 5, 42, "train", strata)
    assert sum(strata[i] == "a" for i in sample) == 3
    assert lists.sample(ids, 10, 42, "train", strata) == ids


@pytest.mark.parametrize("count", [0, -1, 11])
def test_stratification_rejects_out_of_bounds_counts(count):
    ids = [str(i) for i in range(10)]
    strata = {key: "a" if int(key) < 6 else "b" for key in ids}
    with pytest.raises(ValueError, match="eligible"):
        lists.sample(ids, count, 42, "train", strata)


@pytest.mark.parametrize("content", ["id,split\nx,train\n", "split,id\ntrain,a,extra", "split,id\nfoo,bar"])
def test_csv_shape(tmp_path, content):
    path = tmp_path / "tasks.csv"
    path.write_text(content)
    with pytest.raises(ValueError):
        lists.read_ids(path)


def test_cli_uses_released_ids_and_roundtrips(tmp_path, monkeypatch):
    pools = sheet.selection(sheet.SIZES, 42)["members"]
    kinds = {name: "cell" for name in sum(pools.values(), [])}
    monkeypatch.setattr(lists, "sheet_catalog", lambda cache: (pools, kinds, sheet.REVISION))
    args = ["--config", str(TEMPLATE), "--cache", str(tmp_path), "--preset", "skilladam"]
    folder = tmp_path / "first"
    lists.main([*args, "--output", str(folder), "--counts", "20", "10", "30"])
    original = json.loads((folder / "members.json").read_bytes())
    assert lists.sizes(original) == dict(train=20, val=10, test=30)
    assert lists.sizes(lists.read_ids(folder / "reference.json")) == dict(optimization=120, test=280)
    for ext in ("json", "csv"):  # test-lint: allow-loop (roundtrips both json and csv exports generated from the same run)
        out = tmp_path / ext
        lists.main([*args, "--output", str(out), "--ids", str(folder / f"members.{ext}")])
        assert lists.read_ids(out / "members.json") == original
        assert (out / "experiment.yaml").read_bytes() == (folder / "experiment.yaml").read_bytes()
    plan = plan_experiment(folder / "experiment.yaml", tmp_path / "out", operation="prepare")
    assert plan["profile"]["dataset_plan"]["options"]["members"] == original
    assert plan["recipe"]["loop"]["max_attempts"] == 2
    report = json.loads((folder / "selection.json").read_bytes())
    assert report["reference_method"] == "merge_train_val"
    assert report["list_source"].endswith("/data/spreadsheetbench_id_split")
    assert plan["recipe"]["evaluation"]["benchmark"]["config"]["selection_sha256"] == report["selection_sha256"]
    generated = yaml.safe_load((folder / "experiment.yaml").read_bytes())
    assert generated["orchestrator"]["operators"]["rollout"]["config"]["batch_size"] == 10


def test_polyglot_filter_excludes_siblings_without_reassigning_tasks(tmp_path):
    args = Namespace(
        ids=None,
        counts=None,
        fractions=[1, 1, 0.5],
        categories=None,
        exercises=None,
        stratify=False,
        group_exercises=True,
        seed=42,
    )
    pools = dict(train=["go__a", "python__b", "java__c"], val=["go__b", "go__d"], test=["cpp__c", "go__e"])
    kinds = {k: k.split("__")[0] for k in sum(pools.values(), [])}
    result = lists.choose(pools, kinds, args)
    assert result["train"] == pools["train"]
    assert result["val"] == ["go__d"]
    assert result["test"] == ["go__e"]
    args.categories = ["go"]
    assert lists.choose(pools, kinds, args)["test"] == ["go__e"]
    args.categories = ["unknown"]
    with pytest.raises(ValueError, match="categories"):
        lists.choose(pools, kinds, args)
    args.ids = tmp_path / "absent.json"
    with pytest.raises(ValueError, match="filters"):
        lists.choose(pools, kinds, args)


def test_alfworld_custom_roles_and_order():
    from corsi.adapters.benchmark.alfworld import data as games

    ids = dict(train=["train:0002", "train:0000"], val=["val:0007"], test=["test:0020"])
    rows = games.selected_pins(lists.sizes(ids), ids)
    assert [row[0] for row in rows] == sum(ids.values(), [])
    ids["test"] = ["val:0006"]
    with pytest.raises(ValueError, match="wrong split"):
        games.selected_pins(lists.sizes(ids), ids)
    ids["test"] = ["test:0134"]
    with pytest.raises(ValueError, match="Unknown"):
        games.selected_pins(lists.sizes(ids), ids)


def test_native_ids_fit_frozen_experiment(tmp_path):
    from corsi.adapters.benchmark.alfworld import data as games
    from corsi.adapters.benchmark.alfworld.benchmark import expected_games
    from corsi.adapters.benchmark.pinned_data import digest
    from corsi.application.experiment import load_experiment

    config = yaml.safe_load((PROJECT / "examples/alfworld/tsi.yaml").read_bytes())
    members = {split: [] for split in lists.SPLITS}
    for key, _, _ in games.pins():
        members[key.split(":")[0]].append(key)
    expected = {}
    for split, size in [("train", 3553), ("val", 140)]:
        for i in range(len(members[split]), size):
            sha = digest(f"{split}/{i}".encode())
            key = games.native_id(split, sha)
            members[split].append(key)
            expected[key] = sha
    cfg = config["evaluation"]["benchmark"]["config"]
    cfg.update(counts=lists.sizes(members), members=members)
    assert expected.items() <= expected_games(cfg).items()
    config["orchestrator"]["operators"]["rollout"]["config"]["batch_size"] = 1777
    config["target"]["seed"] = str(PROJECT / "examples/alfworld/seed")
    path = tmp_path / "native.yaml"
    path.write_text(yaml.safe_dump(config))
    loaded = load_experiment(path)
    path.write_text(yaml.safe_dump(loaded["config"]))
    assert load_experiment(path)["sha256"] == loaded["sha256"]


@pytest.mark.parametrize(
    ("name", "preset", "pool"),
    [
        ("alfworld", "skillopt", "alfworld"),
        ("alfworld", "skilladam", "alfworld"),
        ("alfworld", "native", "archive"),
        ("spreadsheetbench", "native", "sheet"),
        ("spreadsheetbench", "skillopt", "sheet"),
        ("spreadsheetbench", "skilladam", "sheet"),
        ("polyglot", "native", "dgm"),
        ("polyglot", "dgm", "dgm"),
    ],
)
def test_pool_and_reference_provenance(monkeypatch, name, preset, pool):
    # SkillOpt currently publishes both lists at one revision. Detect accidental cross-dataset lookups.
    monkeypatch.setattr(lists.games, "REVISION", "games-only")
    expected = {
        "alfworld": "games-only",
        "archive": lists.games.ARCHIVE_SHA,
        "sheet": sheet.definition()["split_revision"],
        "dgm": lists.poly.DGM,
    }
    info = lists.provenance(name, preset)
    assert info["list_revision"] == expected[pool]
    if pool == "archive":
        assert info["published_id_revision"] == "games-only"
        assert "valid_seen" in info["list_source"]
    if preset == "native":
        assert info["reference_source"] is None
    elif preset == "skilladam":
        assert "ruc-datalab/SkillAdam/blob/" in info["reference_source"]
        assert info["reference_source"].endswith(f"/{name}_main_results.json")
        assert info["reference_method"] == "merge_train_val"
    else:
        assert info["reference_source"] == info["list_source"]
        assert info["reference_method"] == "published"
