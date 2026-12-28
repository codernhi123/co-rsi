from __future__ import annotations

import json
from pathlib import Path


def test_harness_jev_benchmark_parses_official_harness_and_data_records(tmp_path: Path):
    from corsi.adapters.benchmark.jevbench.benchmark import HarnessAndDataJevBenchmark
    from corsi.kernel.evaluation.evaluator import Task
    from corsi.substrate.preparation import PreparationContext, ScoringContext

    dev_pool = tmp_path / "dev.jsonl"
    dev_pool.write_text(
        json.dumps({"task_id": "d-1", "split": "train", "prompt": "P1", "candidates": ["A", "B"], "gold_index": 0})
        + "\n"
        + json.dumps({"task_id": "d-2", "split": "val", "prompt": "P2", "candidates": ["A", "B"], "gold_index": 1})
        + "\n",
        encoding="utf-8",
    )
    hjb_dir = tmp_path / "HarnessJevBench" / "benchmark"
    hjb_dir.mkdir(parents=True)
    (hjb_dir / "records.jsonl").write_text(
        json.dumps(
            {
                "id": "hjb-1",
                "state": {"messages": [{"role": "user", "content": "check"}]},
                "questions": {"decision": {"type": "noul", "instructions": "Proceed?"}},
                "labels": {"decision": {"label_type": "hard", "value": True}},
                "metadata": {"category": "tool_selection"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    djb_dir = tmp_path / "DataJevBench" / "benchmark"
    djb_dir.mkdir(parents=True)
    (djb_dir / "records.jsonl").write_text(
        json.dumps(
            {
                "id": "djb-1",
                "family": "policy",
                "state": {"doc": "sample"},
                "question": {"type": "choice", "instructions": "Keep or drop?", "criteria": {"KEEP": "k", "DROP": "d"}},
                "labels": ["KEEP", "DROP"],
                "expected": "DROP",
                "provenance": {"subset": "D1"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    run = tmp_path / "run"
    prepared = HarnessAndDataJevBenchmark.prepare(
        {
            "dev_pool_manifest": str(dev_pool),
            "official_harness_jev_root": str(tmp_path / "HarnessJevBench"),
            "official_data_jev_root": str(tmp_path / "DataJevBench"),
            "prob_sum_tolerance": 0.005,
        },
        PreparationContext(run, "run-id", "prepare-id", None),
    )
    tasks_by_id = {t["task_id"]: t for t in prepared["tasks"]}
    assert set(tasks_by_id) == {"d-1", "d-2", "hjb-1", "djb-1"}
    assert tasks_by_id["hjb-1"]["split"] == "test"
    assert tasks_by_id["hjb-1"]["public_input"]["state"] == {"messages": [{"role": "user", "content": "check"}]}
    assert tasks_by_id["djb-1"]["public_input"]["category"] == "D1"
    assert {task_id: task["split"] for task_id, task in tasks_by_id.items()} == {
        "d-1": "train",
        "d-2": "val",
        "hjb-1": "test",
        "djb-1": "test",
    }
    assert prepared["public_artifacts"] == []
    context = ScoringContext(prepared, {}, directory=run, run_id="run-id", root_id="root")
    (private_ref,) = prepared["private_artifacts"]
    assert private_ref["path"] == "preparation/private/jevbench/private_answers.json"
    answers = json.loads(context.read_artifact(private_ref))
    scorer = HarnessAndDataJevBenchmark.create(prepared, context)
    for task_id in ("hjb-1", "djb-1"):  # test-lint: allow-loop (grades two distinct task kinds against the same prepared benchmark)
        assert answers[task_id]["gold_index"] == 1
        row = tasks_by_id[task_id]
        assert {"gold_index", "target_probs"}.isdisjoint(row["public_input"])
        task = Task(task_id, row["content_id"], row["split"], row["public_input"])
        scores = scorer.grade(task, {"payload": {"probabilities": [0.0, 1.0]}}, timeout=1)["scores"]
        assert scores["hard_accuracy"] == 1.0
        assert scores["interface_valid"] == 1.0

    # Re-normalizing an already-canonicalized record with state+question must preserve split & target_probs.
    from corsi.adapters.benchmark.jevbench.benchmark import _normalize_official_record

    normed = _normalize_official_record(
        json.loads((hjb_dir / "records.jsonl").read_text(encoding="utf-8").strip()),
        default_split="val",
    )
    renormed = _normalize_official_record(normed[0])
    assert renormed[0]["split"] == "val"
    assert renormed[0]["candidates"] == ["no", "yes"]
    assert renormed[0]["target_probs"] == [0.0, 1.0]
