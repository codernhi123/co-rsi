from __future__ import annotations

import json
from pathlib import Path

import pytest

from corsi.adapters.target.jev_model import JevBatchServingTarget
from corsi.contracts.model_rsi import ModelRef
from corsi.contracts.models import FileState
from corsi.kernel.evaluation.evaluator import Evaluator, Task
from corsi.substrate.storage.blob_store import BlobStore
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore, build_snapshot
from tests.support.benchmark import evaluation_prepared

pytestmark = pytest.mark.replay_e2e


def test_evaluator_loads_selected_weights_once_and_releases_portable_session(
    tmp_path: Path,
    monkeypatch,
):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    store = SnapshotStore(run_dir, FileRules(lambda _: True, "all"))
    blob_dir = tmp_path / "blobs"
    digest, size = BlobStore(blob_dir).put_bytes(
        json.dumps({"w": [0.0] * 8, "option_bias": [-2.5, 2.5]}).encode(),
        filename="weights.json",
    )
    seed_ref = ModelRef(
        model_id="jev-seed",
        base_model="Qwen/Qwen3.5-4B",
        format="portable_json_weights",
        blob_sha256=digest,
        blob_size_bytes=size,
    )
    snap = store.save(
        build_snapshot(
            {
                "model/checkpoint_ref.json": FileState(seed_ref.to_bytes()),
                "recipe/inference_layout.yaml": FileState(b"temperature: 1.0\nlayout_mode: standard\n"),
            }
        )
    )
    target = JevBatchServingTarget(
        blob_store_dir=str(blob_dir),
        backend="portable_jev",
        runtime={"directory": str(run_dir)},
    )
    resolved_blobs = []
    resolve_blob = target.blob_store.resolve

    def observe_weight_lookup(blob_sha256, **kwargs):
        resolved_blobs.append(blob_sha256)
        return resolve_blob(blob_sha256, **kwargs)

    monkeypatch.setattr(target.blob_store, "resolve", observe_weight_lookup)

    class SimpleJevGrader:
        grading_timeout = 5.0
        grader_id = "g1"
        runtime_id = "r1"
        metrics = {
            "hard_accuracy": dict(unit="fraction", direction="maximize", aggregation="mean", zero_is_failure=True)
        }
        failure_scores = None

        def grade(self, task, output, *, timeout):
            payload = output["payload"]
            state_path = run_dir / "vram_session_state.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            assert state["active"] is True
            assert state["snapshot_id"] == snap.snapshot_id
            assert payload["model_id"] == "jev-seed"
            assert len(payload["probabilities"]) == len(task.public_input["candidates"])
            assert payload["predicted_candidate"] == "No"
            return dict(scores={"hard_accuracy": 1.0}, artifacts=[])

        def aggregate(self, scores):
            return {"hard_accuracy": sum(s["hard_accuracy"] for s in scores) / len(scores)}

    tasks = tuple(
        Task(f"t-{i}", f"c-{i}", "train", {"prompt": f"Question {i}", "candidates": ["Yes", "No"]}) for i in range(5)
    )
    saved_facts = []
    grader = SimpleJevGrader()
    evaluator = Evaluator(
        tasks,
        target,
        grader,
        saved_facts.append,
        prepared=evaluation_prepared(grader, tasks, no_model=True),
    )
    report = evaluator.evaluate(
        run_id="r-1",
        evaluation_id="eval-1",
        snapshot_id=snap.snapshot_id,
        split="train",
    )
    assert report["complete"] and report["valid"] == 5
    assert resolved_blobs == [digest]
    assert target.bind_events == [
        {"event": "enter", "snapshot_id": snap.snapshot_id, "split": "train"},
        {"event": "exit", "snapshot_id": snap.snapshot_id, "split": "train"},
    ]
    vram_state = json.loads((run_dir / "vram_session_state.json").read_text(encoding="utf-8"))
    assert vram_state["active"] is False
