"""Base contract, fail-fast capability validation, and weight merging."""

from __future__ import annotations

import abc
import hashlib
import json
import math
import random
from pathlib import Path

from corsi.contracts.model_rsi import (
    DecontaminationReceipt,
    ModelRef,
    TrainingComputeUsage,
    TrainRecipeConfig,
    TrainResult,
)
from corsi.kernel.checkpoint.training import CheckpointJournal
from corsi.substrate.storage.blob_store import BlobStore


class UnsupportedTrainingKnobError(ValueError):
    """Raised when a TrainRecipeConfig requests a method or knob unsupported by the backend."""


_DEFAULT_RECIPE = TrainRecipeConfig()


def split_train_for_early_stop(
    records: list[dict],
    holdout_ratio: float,
    *,
    seed: int = 42,
) -> tuple[list[dict], list[dict]]:
    """Carve an internal early-stop monitor slice strictly from Train (never touching Val/Test)."""
    if holdout_ratio <= 0.0 or len(records) < 4:
        return list(records), []
    holdout_count = max(1, min(len(records) // 2, int(round(len(records) * holdout_ratio))))
    indexed = list(records)
    rng = random.Random(seed)
    indices = list(range(len(indexed)))
    rng.shuffle(indices)
    holdout_set = set(indices[:holdout_count])
    train_part = [row for idx, row in enumerate(indexed) if idx not in holdout_set]
    monitor_part = [row for idx, row in enumerate(indexed) if idx in holdout_set]
    return train_part, monitor_part


def _flatten_floats(nested: object) -> tuple[list[float], object]:
    """Flatten nested numeric lists into a 1D float vector + structural template."""
    if isinstance(nested, (int, float)):
        return [float(nested)], None
    if isinstance(nested, list):
        flat: list[float] = []
        shape: list[object] = []
        for item in nested:
            sub_flat, sub_shape = _flatten_floats(item)
            flat.extend(sub_flat)
            shape.append((len(sub_flat), sub_shape))
        return flat, shape
    raise TypeError(f"Unsupported weight tensor structure: {type(nested).__name__}")


def _unflatten_floats(flat: list[float], shape: object, offset: int = 0) -> tuple[object, int]:
    if shape is None:
        return flat[offset], offset + 1
    if not isinstance(shape, list):
        raise AssertionError("A non-scalar tensor shape must be a list")
    out = []
    cursor = offset
    for _length, sub_shape in shape:
        if sub_shape is None:
            out.append(flat[cursor])
            cursor += 1
        else:
            rebuilt, cursor = _unflatten_floats(flat, sub_shape, cursor)
            out.append(rebuilt)
    return out, cursor


def linear_merge_tensors(
    base_weights: dict[str, object],
    sources: list[tuple[dict[str, object], float]],
) -> dict[str, object]:
    """Task-arithmetic / linear combination around `base_weights` supporting negative `alpha`."""
    if not sources:
        raise ValueError("linear_merge_tensors requires at least one source")
    merged: dict[str, object] = {}
    for key, base_val in base_weights.items():
        base_flat, shape = _flatten_floats(base_val)
        acc = list(base_flat)
        for src_weights, alpha in sources:
            if key not in src_weights:
                raise ValueError(f"Missing parameter key {key!r} in merge source")
            src_flat, _ = _flatten_floats(src_weights[key])
            if len(src_flat) != len(base_flat):
                raise ValueError(f"Shape mismatch when merging parameter {key!r}")
            for i, value in enumerate(acc):
                acc[i] = value + alpha * (src_flat[i] - base_flat[i])
        rebuilt, _ = _unflatten_floats(acc, shape)
        merged[key] = rebuilt
    return merged


def ties_merge_tensors(
    base_weights: dict[str, object],
    sources: list[tuple[dict[str, object], float]],
    *,
    density: float = 0.5,
) -> dict[str, object]:
    """TIES-Merging (Trim, Elect Sign, Disjoint Merge) across multiple specialist branches."""
    if not sources:
        raise ValueError("ties_merge_tensors requires at least one source")
    if not (0.0 < density <= 1.0):
        raise ValueError("density must be in (0.0, 1.0]")
    merged: dict[str, object] = {}
    for key, base_val in base_weights.items():
        base_flat, shape = _flatten_floats(base_val)
        dim = len(base_flat)
        trimmed_deltas: list[tuple[list[float], float]] = []
        for src_weights, alpha in sources:
            if key not in src_weights:
                raise ValueError(f"Missing parameter key {key!r} in TIES merge source")
            src_flat, _ = _flatten_floats(src_weights[key])
            if len(src_flat) != dim:
                raise ValueError(f"Shape mismatch when TIES-merging parameter {key!r}")
            delta = [src_flat[i] - base_flat[i] for i in range(dim)]
            keep_k = max(1, int(math.ceil(dim * density)))
            if keep_k < dim:
                magnitudes = sorted((abs(v) for v in delta), reverse=True)
                threshold = magnitudes[keep_k - 1]
                delta = [v if abs(v) >= threshold and abs(v) > 0 else 0.0 for v in delta]
            trimmed_deltas.append((delta, alpha))

        result_flat = list(base_flat)
        for i in range(dim):
            mass = sum(alpha * delta[i] for delta, alpha in trimmed_deltas)
            if mass == 0.0:
                continue
            elected_sign = 1.0 if mass > 0.0 else -1.0
            agree_vals: list[float] = []
            agree_weights: list[float] = []
            for delta, alpha in trimmed_deltas:
                directed = alpha * delta[i]
                if directed * elected_sign > 0.0:
                    agree_vals.append(directed)
                    agree_weights.append(abs(alpha))
            if agree_vals:
                denom = sum(agree_weights) or float(len(agree_vals))
                result_flat[i] += sum(agree_vals) / denom
        rebuilt, _ = _unflatten_floats(result_flat, shape)
        merged[key] = rebuilt
    return merged


class TrainerAdapter(abc.ABC):
    """Fourth first-class adapter role: executes model weight updates & multi-branch merges."""

    metering = "external"
    retry_safe = True
    backend_name: str = "trainer"
    supported_methods: frozenset[str] = frozenset()
    supported_finetune_types: frozenset[str] = frozenset({"full", "lora", "merge_only"})
    supported_extra_knobs: frozenset[str] = frozenset()
    unsupported_nondefault_fields: tuple[str, ...] = ()

    def __init__(
        self,
        *,
        blob_store_dir: str,
        checkpoint_root: str | None = None,
        save_every_steps: int = 100,
        keep_rejected_blobs_for_merge: int = 3,
        runtime: dict | None = None,
        **kwargs,
    ) -> None:
        self.runtime = dict(runtime or {})
        self.blob_store = BlobStore(blob_store_dir)
        ckpt_dir = (
            checkpoint_root
            or self.runtime.get("checkpoint_root")
            or str(Path(blob_store_dir).resolve().parent / "trainer_checkpoints")
        )
        self.checkpoint_root = Path(ckpt_dir).resolve()
        self.checkpoint_root.mkdir(parents=True, exist_ok=True)
        self.save_every_steps = int(save_every_steps)
        self.keep_rejected_blobs_for_merge = int(keep_rejected_blobs_for_merge)

    @classmethod
    def from_runtime(cls, config: dict, runtime: dict) -> TrainerAdapter:
        return cls(**config, runtime=runtime)

    def validate_recipe_capabilities(self, recipe_config: TrainRecipeConfig) -> None:
        """Fail-fast capability check preventing silent hyperparameter no-ops."""
        if self.supported_methods and recipe_config.method not in self.supported_methods:
            raise UnsupportedTrainingKnobError(
                f"{type(self).__name__} does not support method={recipe_config.method!r}; "
                f"supported: {sorted(self.supported_methods)}"
            )
        if self.supported_finetune_types and recipe_config.finetune_type not in self.supported_finetune_types:
            raise UnsupportedTrainingKnobError(
                f"{type(self).__name__} does not support finetune_type={recipe_config.finetune_type!r}; "
                f"supported: {sorted(self.supported_finetune_types)}"
            )
        unknown_extra = set(recipe_config.extra_knobs) - set(self.supported_extra_knobs)
        if unknown_extra:
            raise UnsupportedTrainingKnobError(
                f"{type(self).__name__} rejects unsupported extra_knobs {sorted(unknown_extra)} "
                "(fail-fast policy: silent no-ops are forbidden)"
            )
        for field_name in self.unsupported_nondefault_fields:
            current_val = getattr(recipe_config, field_name)
            default_val = getattr(_DEFAULT_RECIPE, field_name)
            if current_val != default_val:
                raise UnsupportedTrainingKnobError(
                    f"{type(self).__name__} does not support non-default {field_name}={current_val!r} "
                    "(fail-fast policy: silent no-ops are forbidden)"
                )

    def train(
        self,
        *,
        parent_ref: ModelRef,
        records: list[dict],
        recipe_config: TrainRecipeConfig,
        output_model_id: str,
        decontamination_receipt: DecontaminationReceipt | None = None,
        slice_scores_hint: dict[str, float] | None = None,
    ) -> TrainResult:
        if not isinstance(recipe_config, TrainRecipeConfig):
            recipe_config = TrainRecipeConfig.from_dict(dict(recipe_config))
        self.validate_recipe_capabilities(recipe_config)
        if recipe_config.method in ("linear_merge", "ties_merge"):
            raise UnsupportedTrainingKnobError(f"Use merge() instead of train() for method={recipe_config.method!r}")
        dataset_sha = (
            decontamination_receipt.dataset_sha256
            if decontamination_receipt is not None
            else hashlib.sha256(json.dumps(records, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        )
        parent_key = parent_ref.blob_sha256 or f"{parent_ref.base_model}@{parent_ref.base_revision}"
        fingerprint = recipe_config.job_fingerprint(
            parent_identities=(parent_key,),
            dataset_sha256=dataset_sha,
        )
        journal = CheckpointJournal(self.checkpoint_root, fingerprint)
        journal.record_start(
            job_fingerprint=fingerprint,
            parent_identities=(parent_key,),
            dataset_sha256=dataset_sha,
            recipe_config=recipe_config,
        )
        resumed_step, resume_payload = journal.load_latest_step()
        train_split, monitor_split = split_train_for_early_stop(
            records,
            recipe_config.early_stop_train_holdout_ratio,
        )
        result = self._execute_train(
            parent_ref=parent_ref,
            train_records=train_split,
            early_stop_records=monitor_split,
            recipe_config=recipe_config,
            output_model_id=output_model_id,
            job_fingerprint=fingerprint,
            journal=journal,
            resumed_from_step=resumed_step,
            resume_payload=resume_payload,
            dataset_sha256=dataset_sha,
            decontamination_receipt=decontamination_receipt,
            slice_scores_hint=slice_scores_hint,
        )

        self._publish_managed_result(result)
        return result

    def set_completion_sink(self, sink):
        """Publish the finished result before returning to the managed caller."""
        self._completion_sink = sink

    def _publish_managed_result(self, result):
        sink = getattr(self, "_completion_sink", None)
        if sink is not None:
            sink(result)

    def merge(
        self,
        *,
        parent_refs: tuple[ModelRef, ...],
        recipe_config: TrainRecipeConfig,
        output_model_id: str,
        slice_scores_hint: dict[str, float] | None = None,
    ) -> TrainResult:
        if not isinstance(recipe_config, TrainRecipeConfig):
            recipe_config = TrainRecipeConfig.from_dict(dict(recipe_config))
        self.validate_recipe_capabilities(recipe_config)
        if recipe_config.method not in ("linear_merge", "ties_merge"):
            raise UnsupportedTrainingKnobError(
                f"merge() requires linear_merge or ties_merge, got {recipe_config.method!r}"
            )
        if not parent_refs:
            raise ValueError("merge() requires at least one parent ModelRef")
        parent_keys = tuple(ref.blob_sha256 or f"{ref.base_model}@{ref.base_revision}" for ref in parent_refs)
        fingerprint = recipe_config.job_fingerprint(
            parent_identities=parent_keys,
            dataset_sha256=None,
        )
        result = self._execute_merge(
            parent_refs=tuple(parent_refs),
            recipe_config=recipe_config,
            output_model_id=output_model_id,
            job_fingerprint=fingerprint,
            slice_scores_hint=slice_scores_hint,
        )

        self._publish_managed_result(result)
        return result

    @abc.abstractmethod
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
        ...

    @abc.abstractmethod
    def _execute_merge(
        self,
        *,
        parent_refs: tuple[ModelRef, ...],
        recipe_config: TrainRecipeConfig,
        output_model_id: str,
        job_fingerprint: str,
        slice_scores_hint: dict[str, float] | None,
    ) -> TrainResult:
        ...

    @staticmethod
    def _make_merged_slice_hint(
        parent_refs: tuple[ModelRef, ...],
        explicit_hint: dict[str, float] | None,
    ) -> dict[str, float]:
        if explicit_hint is not None:
            return dict(explicit_hint)
        keys = sorted({k for ref in parent_refs for k in ref.slice_scores_summary})
        merged_scores: dict[str, float] = {}
        for k in keys:
            vals = [ref.slice_scores_summary[k] for ref in parent_refs if k in ref.slice_scores_summary]
            if vals:
                merged_scores[k] = max(vals)
        return merged_scores

    @staticmethod
    def _zero_merge_compute() -> TrainingComputeUsage:
        return TrainingComputeUsage()
