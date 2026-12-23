"""Deterministic CPU trainer double for unit, recovery, and budget tests."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from corsi.adapters.trainer.base import (
    TrainerAdapter,
    linear_merge_tensors,
    ties_merge_tensors,
)
from corsi.contracts.model_rsi import (
    DecontaminationReceipt,
    ModelRef,
    TrainingComputeUsage,
    TrainRecipeConfig,
    TrainResult,
)
from corsi.kernel.checkpoint.training import CheckpointJournal
from corsi.kernel.dispatch.worker import RecoverableExecutionError
from corsi.substrate.configuration import fields, integer, number, text


class MockTrainerAdapter(TrainerAdapter):
    """Fast CPU test double exercising checkpoint resume, fail-fast checks, and merges."""

    backend_name = "mock_trainer"
    supported_methods = frozenset({"jev_ce_sft", "jev_candidate_rl", "linear_merge", "ties_merge", "causal_sft"})
    supported_finetune_types = frozenset({"full", "lora", "merge_only"})
    supported_extra_knobs = frozenset({"simulate_crash_at_step", "simulated_gpu_seconds"})
    unsupported_nondefault_fields = ()

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir: Path) -> dict:
        cfg = fields(
            config,
            dict(
                save_every_steps=2,
                keep_rejected_blobs_for_merge=3,
                default_total_steps=6,
                simulated_gpu_seconds_per_step=1.0,
                simulated_peak_vram_mb=512.0,
            ),
            ("blob_store_dir",),
        )
        cfg["blob_store_dir"] = str((Path(base_dir) / text(cfg["blob_store_dir"], "blob_store_dir")).resolve())
        integer(cfg["save_every_steps"], "save_every_steps", 1)
        integer(cfg["keep_rejected_blobs_for_merge"], "keep_rejected_blobs_for_merge", 0)
        integer(cfg["default_total_steps"], "default_total_steps", 1)
        number(cfg["simulated_gpu_seconds_per_step"], "simulated_gpu_seconds_per_step", inclusive=True)
        number(cfg["simulated_peak_vram_mb"], "simulated_peak_vram_mb", inclusive=True)
        return cfg

    def __init__(
        self,
        *,
        blob_store_dir: str,
        save_every_steps: int = 2,
        keep_rejected_blobs_for_merge: int = 3,
        default_total_steps: int = 6,
        simulated_gpu_seconds_per_step: float = 1.0,
        simulated_peak_vram_mb: float = 512.0,
        checkpoint_root: str | None = None,
        runtime: dict | None = None,
    ) -> None:
        super().__init__(
            blob_store_dir=blob_store_dir,
            checkpoint_root=checkpoint_root,
            save_every_steps=save_every_steps,
            keep_rejected_blobs_for_merge=keep_rejected_blobs_for_merge,
            runtime=runtime,
        )
        self.default_total_steps = int(default_total_steps)
        self.simulated_gpu_seconds_per_step = float(simulated_gpu_seconds_per_step)
        self.simulated_peak_vram_mb = float(simulated_peak_vram_mb)

    def _load_weights(self, ref: ModelRef) -> dict[str, object]:
        if ref.blob_sha256 is None:
            return {"bias": [0.0, 0.0, 0.0, 0.0]}
        slot = self.blob_store.resolve(ref.blob_sha256)
        return json.loads((slot / "weights.json").read_text(encoding="utf-8"))

    def _publish_weights(self, weights: dict[str, object]) -> tuple[str, int]:
        temp_dir = Path(tempfile.mkdtemp(prefix="mock-out-", dir=str(self.blob_store.staging_dir)))
        try:
            (temp_dir / "weights.json").write_text(json.dumps(weights, sort_keys=True), encoding="utf-8")
            return self.blob_store.put_directory(temp_dir)
        finally:
            import shutil

            shutil.rmtree(temp_dir, ignore_errors=True)

    def _execute_train(
        self,
        *,
        parent_ref: ModelRef,
        train_records: list[dict],
        early_stop_records: list[dict],
        recipe_config: TrainRecipeConfig,
        output_model_id: str,
        job_fingerprint: str,
        journal: CheckpointJournal,
        resumed_from_step: int,
        resume_payload: dict | None,
        dataset_sha256: str,
        decontamination_receipt: DecontaminationReceipt | None,
        slice_scores_hint: dict[str, float] | None,
    ) -> TrainResult:
        total_steps = int(recipe_config.max_steps or self.default_total_steps)
        crash_step = recipe_config.extra_knobs.get("simulate_crash_at_step")
        weights = (
            dict(resume_payload["weights"])
            if resume_payload and "weights" in resume_payload
            else self._load_weights(parent_ref)
        )
        bias = list(weights.get("bias", [0.0, 0.0, 0.0, 0.0]))
        executed_now = 0
        for step in range(resumed_from_step + 1, total_steps + 1):
            for row in train_records:
                gold = int(row.get("gold_index", 0)) % len(bias)
                bias[gold] += float(recipe_config.learning_rate) * 100.0
            weights["bias"] = [round(v, 8) for v in bias]
            executed_now += 1
            if step % recipe_config.save_every_steps == 0 or step == total_steps:
                journal.save_step(step, dict(step=step, weights=weights))
            crash_marker = journal.root / "simulated_crash_fired.flag"
            if crash_step is not None and int(crash_step) == step and not crash_marker.exists():
                crash_marker.parent.mkdir(parents=True, exist_ok=True)
                crash_marker.write_text(str(step), encoding="utf-8")
                raise RecoverableExecutionError(f"Simulated interruption at step {step}")

        blob_sha, blob_bytes = self._publish_weights(weights)
        journal.mark_completed(total_steps, blob_sha)
        explicit_gpu_s = recipe_config.extra_knobs.get("simulated_gpu_seconds")
        gpu_seconds = (
            float(explicit_gpu_s) if explicit_gpu_s is not None else executed_now * self.simulated_gpu_seconds_per_step
        )
        early_metric = float(len(early_stop_records)) if early_stop_records else None
        out_ref = ModelRef(
            model_id=output_model_id,
            base_model=parent_ref.base_model,
            base_revision=parent_ref.base_revision,
            format="portable_json_weights",
            blob_sha256=blob_sha,
            blob_size_bytes=blob_bytes,
            inference_protocol=parent_ref.inference_protocol,
            inference_config_path=parent_ref.inference_config_path,
            parent_model_ids=(parent_ref.model_id,),
            lineage_op=recipe_config.method,
            train_dataset_sha256=dataset_sha256,
            slice_scores_summary=dict(slice_scores_hint or parent_ref.slice_scores_summary),
        )
        return TrainResult(
            model_ref=out_ref,
            job_fingerprint=job_fingerprint,
            resumed_from_step=resumed_from_step,
            completed_steps=total_steps,
            train_loss=max(0.01, 1.0 / (1.0 + total_steps)),
            early_stop_metric=early_metric,
            compute_usage=TrainingComputeUsage(
                gpu_seconds=gpu_seconds,
                train_steps=executed_now,
                peak_vram_mb=self.simulated_peak_vram_mb,
                device_count=1,
            ),
            decontamination=decontamination_receipt,
            metrics=dict(
                resumed_from_step=float(resumed_from_step),
                early_stop_holdout_count=float(len(early_stop_records)),
            ),
        )

    def _execute_merge(
        self,
        *,
        parent_refs: tuple[ModelRef, ...],
        recipe_config: TrainRecipeConfig,
        output_model_id: str,
        job_fingerprint: str,
        slice_scores_hint: dict[str, float] | None,
    ) -> TrainResult:
        by_key = {ref.model_id: ref for ref in parent_refs} | {
            ref.blob_sha256: ref for ref in parent_refs if ref.blob_sha256
        }
        base_weights = self._load_weights(parent_refs[0])
        sources: list[tuple[dict[str, object], float]] = []
        for src_id, alpha in recipe_config.merge_sources:
            if src_id in by_key:
                src_w = self._load_weights(by_key[src_id])
            else:
                slot = self.blob_store.resolve(src_id)
                src_w = json.loads((slot / "weights.json").read_text(encoding="utf-8"))
            sources.append((src_w, alpha))
        if recipe_config.method == "linear_merge":
            merged = linear_merge_tensors(base_weights, sources)
        else:
            merged = ties_merge_tensors(base_weights, sources, density=recipe_config.ties_density)
        blob_sha, blob_bytes = self._publish_weights(merged)
        out_ref = ModelRef(
            model_id=output_model_id,
            base_model=parent_refs[0].base_model,
            base_revision=parent_refs[0].base_revision,
            format="portable_json_weights",
            blob_sha256=blob_sha,
            blob_size_bytes=blob_bytes,
            inference_protocol=parent_refs[0].inference_protocol,
            inference_config_path=parent_refs[0].inference_config_path,
            parent_model_ids=tuple(ref.model_id for ref in parent_refs),
            lineage_op=recipe_config.method,
            train_dataset_sha256=None,
            slice_scores_summary=self._make_merged_slice_hint(parent_refs, slice_scores_hint),
        )
        return TrainResult(
            model_ref=out_ref,
            job_fingerprint=job_fingerprint,
            resumed_from_step=0,
            completed_steps=0,
            train_loss=0.0,
            compute_usage=self._zero_merge_compute(),
            decontamination=None,
            metrics=dict(merged_parent_count=float(len(parent_refs))),
        )
