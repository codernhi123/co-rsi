# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Offline Office provider and immutable task selection contracts."""

import io
import json
import tarfile
from collections import Counter

import pytest

from corsi.adapters.benchmark.binding import experiment_binding, resolve_reference, verify_dataset_inputs
from corsi.adapters.benchmark.registration import registration
from corsi.adapters.benchmark.workbuddy_office import dataset as data


def _archive(entries):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        for name, content in entries:
            item = tarfile.TarInfo(f"{data.SOURCE}/{name}")
            if content is None:
                item.type = tarfile.SYMTYPE
                item.linkname = "../outside"
                tar.addfile(item)
            else:
                item.size = len(content)
                tar.addfile(item, io.BytesIO(content))
    return stream.getvalue()


@pytest.fixture
def office(tmp_path, monkeypatch):
    files = {"shared/verifier/plugin.py": b"private"}
    categories = ["automation-workdir"] * 9 + ["data-file-ops"] * 24 + ["doc-ops"] * 17
    for index, category in enumerate(categories):
        key = f"id-{index}"
        files[f"tasks/{key}/task.toml"] = f'[metadata]\nsource_case="{key}"\ncategory="{category}"'.encode()
    raw = _archive(files.items())
    checksums = {key: data.digest(value) for key, value in files.items()}
    tree = json.dumps(checksums, sort_keys=True, separators=(",", ":")).encode()
    monkeypatch.setattr(data, "SHA256", data.digest(raw))
    monkeypatch.setattr(data, "TREE_SHA256", data.digest(tree))
    (tmp_path / "local.tar.gz").write_bytes(raw)
    return dict(root=tmp_path, base_dir=tmp_path, cache=tmp_path / "cache", offline=True, cancelled=lambda: False)


def test_registered_experiment_recipe_and_roles():
    assert registration("workbuddy_office") == registration("workbuddy_office", "composite")
    assert registration("workbuddy_office").name == "CompositeOffice"
    entry = registration("workbuddy_office", "rule")
    assert entry.task_kind == "sandbox_artifacts"
    provider = entry.dataset_provider()
    options = dict(image="agent", timeout=90)
    config = dict(options, archive="office.tar.gz")
    assert provider.validate_sampling(config)
    assert config["counts"] == dict(train=0, val=0, test=50)
    with pytest.raises(ValueError, match="evaluation-only"):
        provider.validate_run_splits(config, evaluation_only=False, strategy=None)
    binding = resolve_reference(experiment_binding(dict(use="workbuddy_office", variant="rule", config=config)))
    assert binding["name"] == "RuleOffice"
    assert binding["config"] == dict(options, manifest="dataset/manifest.json")


@pytest.mark.parametrize("options", [dict(mode="bad"), dict(seed=True), dict(counts={}), dict(scoring="bad")])
def test_reject_invalid_sampling(options):
    with pytest.raises(ValueError):
        data.DATASET.validate_sampling(dict(image="agent", **options))


def test_local_evolution_and_integrity(office):
    config = dict(archive="local.tar.gz", image="agent", mode="evolution", seed=17)
    plan = data.DATASET.plan_dataset(config, office)
    verify_dataset_inputs(plan)
    first = data.DATASET.materialize_dataset(plan, office)
    root = office["root"] / "dataset"
    manifest = root / "manifest.json"
    rows = list(data.verified_tasks(manifest))
    assert len({key for _, key, _ in rows}) == len(rows) == 50
    assert Counter(split for split, _, _ in rows) == dict(train=30, val=10, test=10)
    allocation = {
        split: Counter(first["tasks"][key]["category"] for key in first["members"][split]) for split in ("val", "test")
    }
    assert allocation == {"val": data.HOLDOUT, "test": data.HOLDOUT}
    other = dict(office, root=office["root"] / "other")
    assert data.DATASET.materialize_dataset(plan, other) == first
    original = manifest.read_bytes()
    first["members"]["test"].reverse()
    manifest.write_bytes(data.encode(first))
    with pytest.raises(ValueError, match="manifest changed"):
        next(data.verified_tasks(manifest))
    manifest.write_bytes(original)
    (root / data.SOURCE / "shared/verifier/plugin.py").write_bytes(b"modified")
    with pytest.raises(ValueError, match="resource checksum"):
        next(data.verified_tasks(manifest))


def test_eval50_offline_cache(office):
    plan = data.DATASET.plan_dataset(dict(image="agent"), office)
    with pytest.raises(ValueError, match="missing"):
        data.DATASET.materialize_dataset(plan, office)
    path = office["cache"] / data.SOURCE / data.ARCHIVE
    path.write_bytes((office["root"] / "local.tar.gz").read_bytes())
    data.DATASET.materialize_dataset(plan, office)
    rows = list(data.verified_tasks(office["root"] / "dataset/manifest.json"))
    assert len({key for split, key, folder in rows if split == "test" and folder.name == key}) == len(rows) == 50
    path.write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        data.DATASET.materialize_dataset(plan, office)


@pytest.mark.parametrize("entries", [[("../escape", b"")], [("link", None)], [("a", b""), ("a", b"")]])
def test_unsafe_archive_rejected(tmp_path, entries, monkeypatch):
    raw = _archive(entries)
    monkeypatch.setattr(data, "SHA256", data.digest(raw))
    path = tmp_path / "local.tar.gz"
    path.write_bytes(raw)
    plan = data.DATASET.plan_dataset(dict(image="agent", archive=path.name), dict(base_dir=tmp_path))
    with pytest.raises(ValueError, match="Unsafe or duplicate"):
        data.DATASET.materialize_dataset(plan, dict(root=tmp_path, cancelled=lambda: False))


@pytest.mark.parametrize("legacy", ["workbuddy", "workbuddy_rule"])
def test_no_legacy_office_registration(legacy):
    with pytest.raises(ValueError, match="Unknown registered benchmark"):
        registration(legacy)


@pytest.mark.parametrize("ids", [None, [], "id-1", ["id-1", "id-1"], [1], [" "], ["id-1 "]])
def test_invalid_task_ids(ids):
    with pytest.raises(ValueError, match="task_ids"):
        data.DATASET.validate_sampling(dict(image="agent", task_ids=ids))


def test_selected_tasks_keep_order_and_verify_full_tree(office):
    ids = ["id-21", "id-1"]
    config = dict(archive="local.tar.gz", image="agent", task_ids=ids)
    plan = data.DATASET.plan_dataset(config, office)
    assert config["counts"] == dict(train=0, val=0, test=2)
    assert not plan["data"]["files"]
    verify_dataset_inputs(plan)
    saved = data.DATASET.materialize_dataset(plan, office)
    root = office["root"] / "dataset"
    manifest = root / "manifest.json"
    assert [(split, key) for split, key, _ in data.verified_tasks(manifest)] == [("test", key) for key in ids]
    saved["members"]["test"].reverse()
    manifest.write_bytes(data.encode(saved))
    with pytest.raises(ValueError, match="manifest changed"):
        next(data.verified_tasks(manifest))
    (root / data.SOURCE / "tasks/id-2/task.toml").write_bytes(b"changed")
    with pytest.raises(ValueError, match="resource checksum"):
        next(data.verified_tasks(manifest))


def test_unknown_task_id(office):
    config = dict(archive="local.tar.gz", image="agent", task_ids=["not-a-task"])
    plan = data.DATASET.plan_dataset(config, office)
    with pytest.raises(ValueError, match="Unknown Office task_ids"):
        data.DATASET.materialize_dataset(plan, office)
