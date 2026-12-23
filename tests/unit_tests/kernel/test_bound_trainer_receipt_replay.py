from __future__ import annotations

import pytest

from corsi.contracts.model_rsi import ModelRef, TrainRecipeConfig
from corsi.substrate.metering.llm_meter import CallContext, UsageMeter
from corsi.substrate.storage.blob_store import (
    ModelCatalog,
)
from corsi.substrate.storage.decontaminate import DecontaminationGuard
from tests.support.mock_trainer import MockTrainerAdapter


@pytest.mark.parametrize("boundary", ["after_completion", "unknown_dispatch"])
def test_trainer_receipt_replays_before_candidate_without_running_backend(tmp_path, monkeypatch, boundary):
    from corsi.kernel.dispatch.worker_model import ArtifactFailure, BoundTrainer

    adapter = MockTrainerAdapter(blob_store_dir=str(tmp_path / "weights"))
    catalog = ModelCatalog(tmp_path / "catalog.json", adapter.blob_store)
    context = CallContext(
        run_id="run",
        purpose="training_compute",
        stage="optimize",
        attempt_id="attempt-0",
        scope_id="run:attempt-0:optimize",
    )
    facts = []
    meter = UsageMeter("run", facts.append)

    def bind(attempt):
        return BoundTrainer(
            directory=tmp_path / attempt,
            adapter=adapter,
            catalog=catalog,
            guard=DecontaminationGuard.from_tasks([]),
            sealed_task_id_hashes=frozenset(),
            meter=meter,
            context=context,
            receipt_root=tmp_path / "receipts",
        )

    inputs = dict(
        parent_ref=ModelRef(model_id="seed", base_model="local", format="portable_json_weights"),
        records=[{"sample_id": "one", "prompt": "alpha", "gold_index": 1}],
        recipe_config=TrainRecipeConfig(max_steps=2),
        output_model_id="trained",
    )
    original = adapter.train
    completed = []

    def interrupted(**kwargs):
        if boundary == "after_completion":
            completed.append(original(**kwargs))
        raise RuntimeError("worker lost before returning the result")

    monkeypatch.setattr(adapter, "train", interrupted)
    with pytest.raises(RuntimeError, match="worker lost"):
        bind("first").train(**inputs)
    assert not facts

    def repeated_training(**kwargs):
        pytest.fail("Completed training must be restored from its receipt")

    monkeypatch.setattr(adapter, "train", repeated_training)
    if boundary == "after_completion":
        assert bind("retry").train(**inputs) == completed[0]
        assert bind("another-retry").train(**inputs) == completed[0]
        assert len(facts) == 1
        assert len(catalog.read_view().list_entries()) == 1
    else:
        with pytest.raises(ArtifactFailure, match="dispatch outcome is unknown"):
            bind("retry").train(**inputs)
        assert not facts
        assert not catalog.read_view().list_entries()
