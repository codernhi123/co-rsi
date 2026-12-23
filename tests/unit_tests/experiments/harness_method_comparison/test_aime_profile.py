# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pinned data/role integrity and the upstream numeric answer protocol."""

import json

import pytest
import yaml

from corsi.adapters.benchmark.aime import data as data


@pytest.fixture
def aime_source(tmp_path, monkeypatch):
    raw = tmp_path / "raw"
    raw.mkdir()
    files = {}
    for year, count in ((2025, 8), (2026, 8)):
        payload = (
            b"\n".join(
                data.encode(dict(id=i, problem=f"{year} problem {i}: what is {i}+1?", answer=str(i + 1)))
                for i in range(count)
            )
            + b"\n"
        )
        name = f"aime{year}.jsonl"
        (raw / name).write_bytes(payload)
        files[name] = dict(url="fixture", sha256=data.digest(payload))
    source = dict(benchmark="AIME", cache_key="fixture", license="fixture", files=files)
    monkeypatch.setattr(data, "definition", lambda: source)
    return raw


def test_flashrsi_prompt_is_explicit_frozen_and_rebuilt(aime_source, tmp_path):
    counts = dict(train=2, val=2, test=2)
    old, old_files, _ = data.build(aime_source, counts=counts, seed=42)
    current, files, _ = data.build(aime_source, counts=counts, seed=42, prompt_protocol="flashrsi-v1")
    assert old["members"] == current["members"]
    assert "prompt_protocol" not in old and current["prompt_protocol"] == "flashrsi-v1"
    assert old_files != files
    assert "Solve the problem. End" in json.loads(files["test.jsonl"].splitlines()[0])["prompt"]
    destination = tmp_path / "prepared"
    data.write_dataset(destination, aime_source, counts=counts, seed=42, prompt_protocol="flashrsi-v1")
    assert data.verify_dataset(destination / "manifest.json") == current
    without_protocol = {key: value for key, value in current.items() if key != "prompt_protocol"}
    (destination / "manifest.json").write_bytes(data.encode(without_protocol))
    with pytest.raises(ValueError, match="changed"):
        data.verify_dataset(destination / "manifest.json")
    changed = dict(current, prompt_protocol="unknown")
    (destination / "manifest.json").write_bytes(data.encode(changed))
    with pytest.raises(ValueError, match="prompt protocol"):
        data.verify_dataset(destination / "manifest.json")


def test_formal_profile_is_neutral_and_does_not_put_dataset_into_target(aime_source, tmp_path, monkeypatch):
    from corsi.application.experiment import prepare_experiment
    from tests.unit_tests.run.experiment_profiles import fixture_source_plan, write_experiment_profile

    config = write_experiment_profile(tmp_path / "aime.yaml", "aime")
    document = yaml.safe_load(config.read_text())
    document["evaluation"]["benchmark"]["config"]["counts"] = dict(train=2, val=2, test=2)
    config.write_text(yaml.safe_dump(document))
    monkeypatch.setattr(data, "sources", lambda *args, **kwargs: aime_source)

    fixture_source_plan(monkeypatch, data.definition(), aime_source)

    def no_smoke(*args, **kwargs):
        raise AssertionError("Formal benchmark must not construct a smoke fixture")

    monkeypatch.setattr("tests.unit_tests.harness.smoke_recipe.prepare", no_smoke)
    path = prepare_experiment(config, tmp_path / "prepared", offline=True, dataset_cache=aime_source.parent)
    recipe = yaml.safe_load(path.read_text())
    assert recipe["loop"]["max_attempts"] == 3
    assert recipe["evaluation"]["benchmark"] == dict(
        use="aime",
        config=dict(manifest="dataset/manifest.json"),
    )
    assert recipe["scope"]["editable"] == ["prompts/system.md"]
    assert not (path.parent / "source/dataset").exists()
    assert (path.parent / "dataset/test.jsonl").exists()
    target_config = yaml.safe_load((path.parent / "source/agent.yaml").read_text())
    assert not target_config["tools"] and not target_config["skills"]
