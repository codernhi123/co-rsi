# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Shared pinned-format raw data fixtures for benchmark and Harness tests."""

import pytest


@pytest.fixture(name="searchqa_source")
def searchqa_source(tmp_path, monkeypatch):
    from corsi.adapters.benchmark.searchqa import data as data

    root = tmp_path / "raw"
    root.mkdir()
    source = dict(benchmark="SearchQA", cache_key="fixture", counts=dict(train=4, dev=4, test=5), files={})
    upstream = dict(metadata={})
    for split, count in source["counts"].items():
        rows = [
            dict(
                id=f"{split}-{i}",
                input=data.PREFIX + f"Context fact {i} remains unchanged." + data.SEPARATOR + f"{split} question {i}?",
                answers=[f"alias {i}", f"another {i}"],
                grader="qa",
                metadata=dict(task_type="searchqa"),
            )
            for i in range(count)
        ]
        payload = b"\n".join(data.encode(row) for row in rows) + b"\n"
        (root / (split + ".jsonl")).write_bytes(payload)
        source["files"][split + ".jsonl"] = dict(sha256=data.digest(payload))
        upstream["metadata"]["sha256." + split] = data.digest(payload)
    payload = data.encode(upstream)
    (root / "manifest.json").write_bytes(payload)
    source["files"]["manifest.json"] = dict(sha256=data.digest(payload))
    monkeypatch.setattr(data, "definition", lambda: source)
    return root
