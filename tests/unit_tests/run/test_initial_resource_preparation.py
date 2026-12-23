# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Preparing an evaluation or evolution run starts from the same resources."""

from corsi.application.experiment import plan_experiment
from corsi.application.harness import prepare_profile
from tests.support.benchmark_sources import searchqa_source as searchqa_source_fixture
from tests.unit_tests.harness.jiuwenswarm.planning_fixtures import _native
from tests.unit_tests.run.experiment_configurations import write_config


def test_preparation_keeps_initial_resources_when_search_is_enabled(searchqa_source, tmp_path, monkeypatch):
    metadata = _native(tmp_path, monkeypatch)
    monkeypatch.setattr(
        "corsi.harness.jiuwenswarm.environment.check_environment",
        lambda *args, **kwargs: dict(metadata, backend="jiuwenswarm"),
    )
    monkeypatch.setattr("corsi.adapters.benchmark.searchqa.data.sources", lambda *args, **kwargs: searchqa_source)
    sources = []
    for mode in ("baseline", "evolution"):
        path = tmp_path / f"{mode}.yaml"
        write_config(
            path,
            mode=mode,
            harness="jiuwenswarm",
            dataset="sampled",
            overrides=dict(evaluation=dict(benchmark=dict(config=dict(counts=dict(train=1, val=1, test=1))))),
        )
        destination = tmp_path / f"prepared-{mode}"
        plan = plan_experiment(path, destination)
        prepare_profile(
            destination,
            backend="jiuwenswarm",
            source_dir=None,
            python_executable=None,
            environment=plan["resolved"]["config"]["target"]["environment"],
            dataset_cache=searchqa_source.parent,
            offline=True,
            cancelled=lambda: False,
            profile=plan["profile"],
        )
        sources.append(
            {
                file.relative_to(destination / "source").as_posix(): file.read_bytes()
                for file in (destination / "source").rglob("*")
                if file.is_file()
            }
        )
    initial, candidate = sources
    assert initial and candidate == initial


__all__ = ["searchqa_source_fixture"]
