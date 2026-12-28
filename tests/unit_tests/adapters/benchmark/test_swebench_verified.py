# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""SWE-bench Verified pinned source, selection and grading isolation."""

from hashlib import sha256
from pathlib import Path

import pytest
import yaml

from corsi.adapters.benchmark.swebench import lite, verified
from corsi.adapters.benchmark.swebench.benchmark import SWEBench
from corsi.adapters.benchmark.swebench.data import SWEBENCH
from corsi.substrate.json_io import load_json_strict
from corsi.substrate.preparation import PreparationContext


def _rows(size=500):
    return [
        {
            "instance_id": f"demo__repo-{index}",
            "repo": "demo/repo",
            "base_commit": "a" * 40,
            "problem_statement": f"Fix issue {index}",
            "patch": "PRIVATE GOLD PATCH",
            "test_patch": "PRIVATE TEST PATCH",
        }
        for index in range(size)
    ]


def _raw(tmp_path, rows):
    parquet = pytest.importorskip("pyarrow.parquet")
    arrow = pytest.importorskip("pyarrow")
    raw = tmp_path / "raw"
    raw.mkdir()
    parquet.write_table(arrow.Table.from_pylist(rows), raw / "test.parquet")
    return raw


def test_verified_source_is_pinned_to_official_revision_and_checksum():
    source = verified.definition()
    revision = "78f471bf655a3137b2e8a75af1501690ec009ec3"
    assert source["cache_key"] == revision
    assert source["files"]["test.parquet"] == {
        "url": f"https://huggingface.co/datasets/SWE-bench/SWE-bench_Verified/resolve/{revision}/data/test-00000-of-00001.parquet",
        "sha256": "030cfd7f2a704c4c0226e7f104c725a3b41230b1d3517f9c915ad7ea5be3fa25",
    }


def test_verified_rejects_cached_parquet_with_wrong_checksum(tmp_path):
    cached = tmp_path / verified.definition()["cache_key"]
    cached.mkdir()
    (cached / "test.parquet").write_bytes(b"corrupt parquet")
    destination = tmp_path / "dataset"
    counts = {"train": 1, "val": 0, "test": 0}

    with pytest.raises(ValueError, match=r"Dataset source checksum changed: test\.parquet"):
        verified.prepare(destination, tmp_path, None, counts, 42, offline=True, cancelled=lambda: False)
    assert not (destination / "manifest.json").exists()


def test_verified_sampling_is_repeatable_and_private(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.swebench import official, workspace_source

    raw = _raw(tmp_path, _rows())
    monkeypatch.setattr(verified, "fetch_sources", lambda *args, **kwargs: raw)
    monkeypatch.setattr(
        workspace_source,
        "cached_checkout",
        lambda repo, commit, **kwargs: {"key": "b" * 64, "sha256": "b" * 64},
    )
    config = {
        "source": "swebench_verified_v1",
        "seed": 42,
        "counts": {"train": 2, "val": 1, "test": 1},
    }
    assert SWEBENCH.validate_sampling(config)
    plan = SWEBENCH.plan_dataset(config, {"cancelled": lambda: False})
    assert plan["data"] == verified.definition()
    observed = []
    prepared_dependencies = []

    def freeze_dependencies(rows, *, offline, cancelled):
        assert offline and not cancelled()
        prepared_dependencies.append([row["instance_id"] for row in rows])

    monkeypatch.setattr(official, "prepare_dependencies", freeze_dependencies)
    for name in ("first", "second"):  # test-lint: allow-loop (compares two consecutive materializations for repeatability)
        root = tmp_path / name
        root.mkdir()
        SWEBENCH.materialize_dataset(
            plan,
            {"root": root, "cache": tmp_path, "offline": True, "cancelled": lambda: False},
        )
        manifest = root / "dataset/manifest.json"
        entries = load_json_strict(manifest.read_bytes())
        assert [entry["split"] for entry in entries] == ["train", "train", "val", "test"]
        ids = [entry["instance"]["instance_id"] for entry in entries]
        assert len(set(ids)) == 4
        observed.append(ids)
        prepared = SWEBench.prepare(
            {"manifest": str(manifest)},
            PreparationContext(root, name, "prepare", None),
        )
        assert prepared["conditions"]["primary_metric"] == "resolved"
        assert prepared["conditions"]["execution"]["result"] == {"kind": "git_patch"}
        assert all(set(task["public_input"]) == {"prompt"} for task in prepared["tasks"])
        assert "PRIVATE GOLD PATCH" not in str(prepared["tasks"])
        assert "PRIVATE TEST PATCH" not in str(prepared["tasks"])
        private = prepared["private_artifacts"][0]
        assert private["sha256"] == sha256((root / private["path"]).read_bytes()).hexdigest()
        assert "PRIVATE TEST PATCH" in (root / private["path"]).read_text()
    assert observed[0] == observed[1]
    assert prepared_dependencies == observed


def test_verified_explicit_membership_and_invalid_requests(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.swebench import official, workspace_source

    raw = _raw(tmp_path, _rows())
    monkeypatch.setattr(verified, "fetch_sources", lambda *args, **kwargs: raw)
    monkeypatch.setattr(
        workspace_source,
        "cached_checkout",
        lambda repo, commit, **kwargs: {"key": "b" * 64, "sha256": "b" * 64},
    )
    monkeypatch.setattr(official, "prepare_dependencies", lambda *args, **kwargs: None)
    instances = {"train": ["demo__repo-4"], "val": [], "test": ["demo__repo-2"]}
    counts = {"train": 1, "val": 0, "test": 1}
    config = {"source": "swebench_verified_v1", "seed": 1, "counts": counts, "instances": instances}
    assert SWEBENCH.validate_sampling(config)
    destination = tmp_path / "frozen"
    verified.prepare(destination, tmp_path, instances, counts, 1, offline=True, cancelled=lambda: False)
    entries = load_json_strict((destination / "manifest.json").read_bytes())
    assert [entry["instance"]["instance_id"] for entry in entries] == ["demo__repo-4", "demo__repo-2"]
    duplicate = {"train": ["demo__repo-2"], "val": [], "test": ["demo__repo-2"]}
    with pytest.raises(ValueError, match="distinct"):
        SWEBENCH.validate_sampling({**config, "instances": duplicate})
    with pytest.raises(ValueError, match="only 500"):
        SWEBENCH.validate_sampling({**config, "counts": {"train": 500, "val": 0, "test": 1}, "instances": None})
    with pytest.raises(ValueError, match="Unknown"):
        verified.prepare(
            tmp_path / "unknown",
            tmp_path,
            {"train": [], "val": [], "test": ["missing"]},
            {"train": 0, "val": 0, "test": 1},
            1,
            offline=True,
            cancelled=lambda: False,
        )
    with pytest.raises(ValueError, match="explicit"):
        lite.validate_selection(None, counts)


def test_verified_rejects_dataset_membership_drift(tmp_path):
    raw = _raw(tmp_path, _rows(499))
    with pytest.raises(ValueError, match="membership"):
        verified._selection(raw, {"train": 1, "val": 0, "test": 1}, 42)


def test_verified_source_binds_through_experiment_planner(tmp_path):
    from corsi.application.experiment import plan_experiment

    project = Path(__file__).resolve().parents[4]
    baseline = project / "examples/swebench/dsh-baseline.yaml"
    config = yaml.safe_load(baseline.read_text(encoding="utf-8"))
    config["name"] = "verified-plan-check"
    config["evaluation"]["benchmark"]["config"] = {
        "source": "swebench_verified_v1",
        "seed": 42,
        "counts": {"train": 0, "val": 0, "test": 1},
    }
    experiment = tmp_path / "experiment.yaml"
    experiment.write_text(yaml.safe_dump(config), encoding="utf-8")
    plan = plan_experiment(experiment, tmp_path / "output")
    assert plan["recipe"]["evaluation"]["benchmark"] == {
        "use": "swebench",
        "config": {"manifest": "dataset/manifest.json"},
    }
    assert plan["profile"]["dataset_plan"]["data"] == verified.definition()


def test_arm64_recipe_selects_only_available_images_and_pins_grading(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.swebench import benchmark, local_images
    from corsi.application.experiment import plan_experiment

    project = Path(__file__).resolve().parents[4]
    example = project / "examples/swebench/jiuwenswarm-verified-skill-arm64.yaml"
    plan = plan_experiment(example, tmp_path / "output")
    config = plan["recipe"]["evaluation"]["benchmark"]["config"]
    images = config["local_images"]
    assert images == dict(arch="arm64", namespace="co-rsi-local", tag="verified")
    assert plan["profile"]["dataset_plan"]["options"]["local_images"] == images
    raw = _raw(tmp_path, _rows())
    pinned = {f"demo__repo-{i}": f"sha256:{i:064x}" for i in range(3)}
    monkeypatch.setattr(local_images, "available_instances", lambda ids, options: pinned)
    counts = dict(train=1, val=1, test=1)
    selected = verified._selection(raw, counts, 42, local_images=images)
    assert {ids[0] for ids in selected.values()} == set(pinned)
    with pytest.raises(ValueError, match="Not enough"):
        verified._selection(raw, dict(counts, train=2), 42, local_images=images)
    monkeypatch.setattr(benchmark, "available_instances", lambda ids, options: pinned)
    manifest = tmp_path / "manifest.json"
    entries = [
        dict(split=split, instance=row, workspace_artifact={"key": "b" * 64, "sha256": "c" * 64})
        for split, row in zip(counts, _rows(3), strict=True)
    ]
    manifest.write_bytes(benchmark.encode(entries))
    resolved = SWEBench.resolve_config(dict(config, manifest=str(manifest)), base_dir=tmp_path)
    prepared = SWEBench.prepare(resolved, PreparationContext(tmp_path, "arm", "prepare", None))
    assert prepared["conditions"]["grader_id"] != SWEBench.grader_id
    assert SWEBench.create(prepared, None).images == {"local_images": images}
    private = load_json_strict((tmp_path / prepared["private_artifacts"][0]["path"]).read_bytes())
    assert {key: value["image_id"] for key, value in private.items()} == pinned
    prepared["conditions"]["grading"]["local_images"]["tag"] = "changed"
    with pytest.raises(ValueError, match="conditions changed"):
        SWEBench.create(prepared, None)


@pytest.mark.parametrize("invalid", [None, {}, {"arch": "arm64", "namespace": "../other", "tag": "verified"}])
def test_local_image_options_reject_invalid_profiles(invalid):
    with pytest.raises(ValueError, match="local_images"):
        SWEBENCH.validate_sampling({"manifest": "manifest.json", "local_images": invalid})
