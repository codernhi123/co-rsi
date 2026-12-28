# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Prepare and reload supplied MuSiQue JSONL without a model call."""

import json

from corsi.adapters.benchmark.musique.data import (
    SCORING,
    build_local,
    verify_local_dataset,
    write_local_dataset,
)


def test_jsonl_encodings_freeze_the_same_musique_tasks(tmp_path):
    records = [
        dict(
            id=task_id,
            question=f"What is the answer for {task_id}?",
            answer="PRIVATE_ANSWER",
            answer_aliases=["42"],
            answerable=True,
            paragraphs=[dict(title="Places", paragraph_text="A\u2028B")],
            question_decomposition=[dict(question="PRIVATE_DECOMPOSITION")],
        )
        for task_id in ("z-last", "a-first")
    ]
    payloads_by_encoding = []
    for encoding, ensure_ascii in (("literal", False), ("escaped", True)):  # test-lint: allow-loop (compares frozen payloads across two encodings for identity)
        source = tmp_path / f"{encoding}.jsonl"
        source.write_text(
            "".join(json.dumps(record, ensure_ascii=ensure_ascii) + "\n" for record in records),
            encoding="utf-8",
        )
        manifest, payloads = build_local({"test": source}, SCORING, cancelled=lambda: False)
        output = tmp_path / encoding
        write_local_dataset(output, manifest, payloads)
        source.unlink()
        frozen, splits = verify_local_dataset(output / "manifest.json", SCORING)
        assert frozen["members"] == {"test": ["z-last", "a-first"]}
        first, second = splits["test"]
        assert (first["task_id"], second["task_id"]) == ("z-last", "a-first")
        assert all("Places: A\u2028B" in task["prompt"] for task in (first, second))
        assert all("PRIVATE_" not in task["prompt"] for task in (first, second))
        assert all(json.loads(task["expected"]) == ["PRIVATE_ANSWER", "42"] for task in (first, second))
        assert not (output / "train.jsonl").exists()
        payloads_by_encoding.append(payloads)
    assert payloads_by_encoding[0] == payloads_by_encoding[1]
