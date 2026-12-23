# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Step journal for one training job, and selection of a backend's numbered resume directory."""

from __future__ import annotations

import json
from pathlib import Path

from corsi.contracts.model_rsi import TrainRecipeConfig
from corsi.substrate.storage._archive_storage import durable_publish, encode_json


class CheckpointJournal:
    """Durable step-level checkpoint tracker keyed by deterministic `job_fingerprint`."""

    def __init__(self, checkpoint_root: str | Path, job_fingerprint: str) -> None:
        self.root = Path(checkpoint_root).resolve() / job_fingerprint
        self.root.mkdir(parents=True, exist_ok=True)
        self.journal_path = self.root / "journal.json"

    def load(self) -> dict | None:
        if not self.journal_path.is_file():
            return None
        return json.loads(self.journal_path.read_text(encoding="utf-8"))

    def record_start(
        self,
        *,
        job_fingerprint: str,
        parent_identities: tuple[str, ...],
        dataset_sha256: str | None,
        recipe_config: TrainRecipeConfig,
    ) -> dict:
        existing = self.load()
        if existing is not None:
            if existing.get("job_fingerprint") != job_fingerprint:
                raise ValueError("Checkpoint journal fingerprint mismatch")
            return existing
        state = dict(
            schema_version=1,
            job_fingerprint=job_fingerprint,
            parent_identities=list(parent_identities),
            dataset_sha256=dataset_sha256,
            recipe=recipe_config.to_dict(),
            latest_step=0,
            latest_checkpoint=None,
            completed=False,
        )
        durable_publish(self.journal_path, encode_json(state), replace=True)
        return state

    def save_step(self, step: int, payload: dict) -> Path:
        step_file = self.root / f"step-{step:06d}.json"
        durable_publish(step_file, encode_json(payload), replace=True)
        current = self.load() or {}
        current.update(
            latest_step=int(step),
            latest_checkpoint=step_file.name,
            completed=False,
        )
        durable_publish(self.journal_path, encode_json(current), replace=True)
        return step_file

    def load_latest_step(self) -> tuple[int, dict | None]:
        state = self.load()
        if not state or not state.get("latest_checkpoint"):
            return 0, None
        ckpt_path = self.root / state["latest_checkpoint"]
        if not ckpt_path.is_file():
            return 0, None
        return int(state["latest_step"]), json.loads(ckpt_path.read_text(encoding="utf-8"))

    def mark_completed(self, final_step: int, blob_sha256: str) -> None:
        state = self.load() or {}
        state.update(
            latest_step=int(final_step),
            completed=True,
            output_blob_sha256=blob_sha256,
        )
        durable_publish(self.journal_path, encode_json(state), replace=True)


def latest_numbered_checkpoint(directory: Path, *, prefix: str = "checkpoint-") -> Path | None:
    """Return the highest numbered backend directory, such as LLaMA-Factory's checkpoint-N."""
    found = {}
    for path in Path(directory).glob(prefix + "*"):
        suffix = path.name.removeprefix(prefix)
        if path.is_dir() and suffix.isdigit():
            found[int(suffix)] = path
    if not found:
        return None
    return found.get(max(found))
