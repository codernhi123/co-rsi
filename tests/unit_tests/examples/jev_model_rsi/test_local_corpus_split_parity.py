from __future__ import annotations

import json
from pathlib import Path

import pytest

from examples.jev_model_rsi.src.local_corpus_benchmark import prepare_local_corpus_hotpotqa


def test_extending_validation_keeps_local_corpus_test_rows_identical(tmp_path: Path) -> None:
    def prepare(root: Path, val_count: int) -> dict:
        inputs = tmp_path / f"{root.name}-inputs"
        inputs.mkdir()
        counts = {"train": 1, "val": val_count, "test": 2}
        for split, count in counts.items():
            path = inputs / f"{split}.jsonl"
            rows = [
                {
                    "id": f"{split}-{index}",
                    "question": f"Locate {split} topic {index}?",
                    "answer": "Lisbon",
                    "context": [[f"{split}-{index}", ["The meeting was in Lisbon."]]],
                }
                for index in range(count)
            ]
            path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        prepared = prepare_local_corpus_hotpotqa(
            root,
            cache_root=tmp_path / "cache",
            counts=counts,
            seed=42,
            offline=True,
            splits_dir=inputs,
        )
        assert (root / "_raw_hotpotqa" / "manifest.json").is_file()
        return json.loads(prepared.read_bytes())

    smaller = tmp_path / "smaller"
    larger = tmp_path / "larger"
    assert prepare(smaller, 2)["counts"] == {"train": 1, "val": 2, "test": 2}
    assert prepare(larger, 4)["counts"] == {"train": 1, "val": 4, "test": 2}

    small_test = (smaller / "test.jsonl").read_bytes()
    assert (larger / "test.jsonl").read_bytes() == small_test
    rows = [json.loads(line) for line in small_test.splitlines()]
    assert [row["task_id"] for row in rows] == ["test-0", "test-1"]
    assert [row["prompt"] for row in rows] == [
        "Corpus: $CORSI_CORPUS_DIR\nQ: Locate test topic 0?",
        "Corpus: $CORSI_CORPUS_DIR\nQ: Locate test topic 1?",
    ]


def test_incomplete_raw_directory_is_preserved_before_reading_inputs(tmp_path):
    raw = tmp_path / "_raw_hotpotqa"
    raw.mkdir()
    partial = raw / "train.jsonl"
    partial.write_bytes(b"incomplete input")

    with pytest.raises(FileExistsError, match="missing manifest.json") as exc:
        prepare_local_corpus_hotpotqa(tmp_path, cache_root=tmp_path / "missing", counts={})

    assert str(raw) in str(exc.value)
    assert list(raw.iterdir()) == [partial]
    assert partial.read_bytes() == b"incomplete input"
    assert not (tmp_path / "corpus").exists()
