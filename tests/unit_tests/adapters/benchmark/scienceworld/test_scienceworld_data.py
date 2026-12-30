# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Verify native split identity, deterministic selection and the public example."""

import sys
from pathlib import Path

import pytest
import yaml

from corsi.adapters.benchmark import binding
from corsi.adapters.benchmark.pinned_data import digest, encode
from corsi.adapters.benchmark.registration import registration
from corsi.adapters.benchmark.scienceworld import data, simulator
from corsi.adapters.benchmark.scienceworld.benchmark import ScienceWorldBenchmark
from corsi.application.experiment import load_experiment
from scripts import select_st
from tests.support.paths import PROJECT


def options(**changes):
    config = dict(scienceworld_python=sys.executable, **changes)
    return ScienceWorldBenchmark.resolve_config(config, base_dir=PROJECT)


def test_full_catalog_covers_every_official_variation_once():
    assert len(data.CATALOG) == 30
    assert digest(encode(data.CATALOG)) == "b793b3a4e081f69589519c79126773f1af52666bdcef75e8434c010e75494aa1"
    full = data.selection(options(counts=dict.fromkeys(data.SPLITS, "all")))["members"]
    assert [len(full[split]) for split in data.SPLITS] == [3592, 1796, 1819]
    identities = set()
    for family, sizes in data.CATALOG.items():
        start = 0
        for split, size in zip(data.SPLITS, sizes, strict=True):
            games = [game for game in full[split] if game["family"] == family]
            assert sorted(game["variation"] for game in games) == list(range(start, start + size))
            identities.update(data.make_task(split, game).task_id for game in games)
            start += size
    assert len(identities) == 7207


def test_order_is_stable_and_subsets_are_nested():
    families = ["boil", "melt"]
    first = data.selection(options(families=families, seed=7))
    assert first == data.selection(options(families=["melt", "boil"], seed=7))
    assert first["members"] != data.selection(options(families=families, seed=8))["members"]
    more = data.selection(options(families=families, seed=7, counts=dict(train=5, val=1, test=1)))
    assert first["members"]["train"] == more["members"]["train"][:2]
    assert first["members"]["val"] == more["members"]["val"]
    assert first["members"]["test"] == more["members"]["test"]
    assert set(game["family"] for games in more["members"].values() for game in games) <= set(families)


@pytest.mark.parametrize("changes", [
    dict(seed=False), dict(families=[]), dict(families="boil"), dict(families=[None]),
    dict(families=["boil", "boil"]), dict(families=["../boil"]), dict(simplifications="easy"),
    dict(counts=dict(train=1, val=1)), dict(counts=dict(train=1, val=True, test=1)),
    dict(counts=dict(train=1, val=0, test=1)), dict(counts=dict(train="all", val=1, test=1)),
    dict(families=["boil"], counts=dict(train=15, val=1, test=1)),
])
def test_invalid_options_fail_before_launch(changes):
    with pytest.raises(ValueError):
        options(**changes)


@pytest.mark.parametrize("dev", [[1], [3], [2, 2]])
def test_rejects_upstream_overlap_gaps_and_reordering(dev):
    class CatalogSource:
        def get_task_names(self):
            return ["boil"]

        def load(self, *args):
            assert args == ("boil", 0, "", False)

        def get_variations_train(self):
            return [0, 1]

        def get_variations_dev(self):
            return dev

        def get_variations_test(self):
            return [3]

        def get_max_variations(self, name):
            return 4

    with pytest.raises(ValueError, match="partition"):
        simulator.catalog(CatalogSource())


def test_registered_example_round_trip_and_venv_symlink(tmp_path):
    path = PROJECT / "examples/scienceworld/recipe.yaml"
    config = load_experiment(path)["config"]
    assert load_experiment(path, content=yaml.safe_dump(config).encode())["config"] == config
    ref = config["evaluation"]["benchmark"]
    assert registration("scienceworld").task_kind == "interactive_env"
    assert binding.resolve_type(ref) is ScienceWorldBenchmark
    assert config["target"]["backend"] == "liteagent"
    assert ref["config"]["scienceworld_python"] == str(path.parent / ".venvs/scienceworld/bin/python")
    assert (path.parent / "seed/skills/scienceworld/SKILL.md").is_file()
    with pytest.raises(ValueError, match="does not declare"):
        registration("scienceworld", "easy")
    link = tmp_path / "venv-python"
    link.symlink_to(Path(sys.executable))
    actual = ScienceWorldBenchmark.resolve_config(dict(scienceworld_python=link.name), base_dir=tmp_path)
    assert actual["scienceworld_python"] == str(link)


def test_explicit_experiment_binding_matches_registered_recipe():
    path = PROJECT / "examples/scienceworld/recipe.yaml"
    named = load_experiment(path)["config"]
    raw = yaml.safe_load(path.read_bytes())
    raw["evaluation"]["benchmark"] = binding.resolve_reference(raw["evaluation"]["benchmark"])
    explicit = load_experiment(path, content=yaml.safe_dump(raw).encode())["config"]
    assert explicit["target"] == named["target"]
    assert explicit["evaluation"]["benchmark"] == binding.resolve_reference(named["evaluation"]["benchmark"])
    assert ScienceWorldBenchmark.task_kind == registration("scienceworld").task_kind


def test_registry_changes_still_select_generic_benchmark_consumers():
    rules = select_st.load_st_rules(PROJECT)
    changes = [select_st.ChangedEntry("M", "corsi/adapters/benchmark/registry.py")]
    generic = {"tests/system_tests/run/experiments/test_qa_evolution.py", "tests/system_tests/cli/test_external_benchmark.py"}
    plan = select_st.build_st_plan(PROJECT, changes, rules, ci_smoke_files=set())
    assert generic <= set(plan.replay_e2e)
    changes.append(select_st.ChangedEntry("A", "corsi/adapters/benchmark/scienceworld/benchmark.py"))
    combined = select_st.build_st_plan(PROJECT, changes, rules, ci_smoke_files=set())
    assert generic | {"tests/system_tests/examples/scienceworld/test_scienceworld_interactive.py"} <= set(combined.replay_e2e)
    assert "tests/system_tests/examples/scienceworld/test_scienceworld_live.py" in combined.live_env
