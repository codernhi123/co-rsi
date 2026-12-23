# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Pinned data/role integrity and the upstream numeric answer protocol."""

import json
from urllib import request

import pytest

from corsi.adapters.benchmark.aime import data as data
from corsi.adapters.benchmark.aime.benchmark import AIME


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


def test_dataset_roles_are_deterministic_and_all_artifacts_are_checked(aime_source, tmp_path):
    config = dict(counts=dict(train=2, val=2, test=2), seed=42)
    manifest, files, _ = data.build(aime_source, **config)
    assert (manifest, files) == data.build(aime_source, **config)[:2]
    assert all(member.startswith("aime2025:") for member in manifest["members"]["train"])
    assert all(member.startswith("aime2026:") for split in ("val", "test") for member in manifest["members"][split])
    assert not set(manifest["members"]["train"]) & set(manifest["members"]["val"])
    full, _, _ = data.build(aime_source, counts=dict.fromkeys(("train", "val", "test"), "all"), seed=42)
    assert full["counts"]["train"] == 8
    assert len(set(full["members"]["val"]) | set(full["members"]["test"])) == 8
    assert not set(full["members"]["val"]) & set(full["members"]["test"])
    root = tmp_path / "dataset"
    data.write_dataset(root, aime_source, **config)
    assert data.verify_dataset(root / "manifest.json") == manifest
    (root / "test.jsonl").write_bytes(files["test.jsonl"].replace(b'"expected": "', b'"expected": "999'))
    with pytest.raises(ValueError, match="changed"):
        data.verify_dataset(root / "manifest.json")
    with pytest.raises(ValueError, match="positive"):
        data.build(aime_source, counts=dict(train=True, val=1, test=1), seed=0)
    (aime_source / "aime2026.jsonl").write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        data.build(aime_source, counts=dict(train=1, val=1, test=1), seed=0)


def test_cross_year_content_overlap_is_rejected_before_sampling(aime_source):
    first = json.loads((aime_source / "aime2025.jsonl").read_text().splitlines()[0])
    target = aime_source / "aime2026.jsonl"
    rows = [json.loads(line) for line in target.read_text().splitlines()]
    rows[-1]["problem"] = first["problem"]
    target.write_bytes(b"\n".join(data.encode(row) for row in rows) + b"\n")
    data.definition()["files"][target.name]["sha256"] = data.digest(target.read_bytes())
    with pytest.raises(ValueError, match="Duplicate content"):
        data.build(aime_source, counts=dict(train=1, val=1, test=1), seed=0)


def test_offline_missing_cache_never_downloads(tmp_path, aime_source, monkeypatch):
    def network_forbidden(*args, **kwargs):
        raise AssertionError("Offline preparation contacted the network")

    monkeypatch.setattr(request, "urlopen", network_forbidden)
    with pytest.raises(ValueError, match="Offline AIME source is missing"):
        data.sources(tmp_path / "empty-cache", offline=True)


@pytest.mark.parametrize(
    "answer,expected,correct",
    [
        (r"Reasoning \boxed{007}", "7", True),
        (r"\boxed{3}\n\boxed{", "3", False),
    ],
)
def test_scoring_matches_flashrsi_final_integer_protocol(answer, expected, correct):
    assert AIME.score_answer(answer, expected, "aime") == dict(correct=int(correct))
