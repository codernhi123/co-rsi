"""Synthetic archives only. Never publish GPQA records in test fixtures."""

import csv
import io
import json
from zipfile import ZipFile

import pytest

from corsi.adapters.benchmark.gpqa import data


def _archive(tmp_path, monkeypatch, *, mismatch=False, duplicate=False):
    rows = [[f"id{i}", f"Question {i}", "good", "wrong", "another", "last"] for i in range(9)]
    rows[1][3] = "good"
    if duplicate:
        rows[3][1] = rows[0][1].upper()
    diamond = [rows[0][:], rows[-1][:]]
    if mismatch:
        diamond[0][1] = "Changed"
    path = tmp_path / data.FILE
    with ZipFile(path, "w") as archive:
        for name, subset in [("main", rows), ("diamond", diamond)]:
            stream = io.StringIO()
            writer = csv.writer(stream)
            writer.writerow(["Record ID", *data.FIELDS])
            writer.writerows(subset)
            archive.writestr(f"dataset/gpqa_{name}.csv", stream.getvalue())
    source = data.definition()
    source["files"][data.FILE]["sha256"] = data.digest(path.read_bytes())
    monkeypatch.setattr(data, "definition", lambda: source)


def test_diamond_is_sealed_and_choices_are_reproducible(tmp_path, monkeypatch):
    _archive(tmp_path, monkeypatch)
    counts = dict.fromkeys(data.SPLITS, "all")
    m, files, _ = data.build(tmp_path, counts=counts, seed=13)
    assert m["counts"] == dict(train=4, val=2, test=2)
    assert m["excluded_ambiguous_ids"] == ["id1"]
    assert set(m["members"]["test"]) == {"gpqa:id0", "gpqa:id8"}
    other, _, _ = data.build(tmp_path, counts=counts, seed=9)
    assert sum(map(len, m["members"].values())) == len(set().union(*m["members"].values()))
    for role, ids in m["members"].items():
        assert set(ids) == set(other["members"][role])
        for line in files[role + ".jsonl"].splitlines():
            item = json.loads(line)
            assert f"{item['answer']}. good" in item["prompt"]
    root = tmp_path / "frozen"
    data.write_dataset(root, tmp_path, counts=counts, seed=13)
    manifest = root / "manifest.json"
    assert data.verify_dataset(manifest) == m
    manifest.write_text(json.dumps(dict(m, members={})), encoding="utf-8")
    with pytest.raises(ValueError, match="changed"):
        data.verify_dataset(manifest)
    manifest.write_text(json.dumps(m), encoding="utf-8")
    (root / "train.jsonl").write_bytes(files["test.jsonl"])
    with pytest.raises(ValueError, match="changed"):
        data.verify_dataset(root / "manifest.json")
    (root / "raw" / data.FILE).write_bytes(b"changed")
    with pytest.raises(ValueError, match="checksum"):
        data.verify_dataset(root / "manifest.json")


@pytest.mark.parametrize("options", [{"duplicate": True}, {"mismatch": True}])
def test_reject_overlap_or_mismatched_diamond(tmp_path, monkeypatch, options):
    _archive(tmp_path, monkeypatch, **options)
    with pytest.raises(ValueError, match="Duplicate|subset"):
        data.build(tmp_path, counts=dict.fromkeys(data.SPLITS, "all"), seed=42)


def test_reject_oversampling(tmp_path, monkeypatch):
    _archive(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="count"):
        data.build(tmp_path, counts=dict(train=1, val=1, test=3), seed=42)
