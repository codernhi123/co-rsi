"""Contracts for model-parameter evolution, blob references, and managed training."""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Protocol

ModelFormat = str
InferenceProtocol = str
TrainMethod = str
FinetuneType = str

BUILTIN_MODEL_FORMATS: frozenset[str] = frozenset(
    {"hf_full_safetensors", "peft_lora", "gguf", "portable_json_weights"}
)
BUILTIN_INFERENCE_PROTOCOLS: frozenset[str] = frozenset(
    {"jev_systemone", "openai_chat", "openai_responses"}
)
BUILTIN_TRAIN_METHODS: frozenset[str] = frozenset(
    {
        "jev_ce_sft",
        "jev_candidate_rl",
        "linear_merge",
        "ties_merge",
        "causal_sft",
        "causal_dpo",
        "agentic_grpo",
    }
)
BUILTIN_FINETUNE_TYPES: frozenset[str] = frozenset({"full", "lora", "merge_only"})

# Backward-compatible aliases exposing the built-in identifier sets.
VALID_MODEL_FORMATS: frozenset[str] = BUILTIN_MODEL_FORMATS
VALID_INFERENCE_PROTOCOLS: frozenset[str] = BUILTIN_INFERENCE_PROTOCOLS
VALID_TRAIN_METHODS: frozenset[str] = BUILTIN_TRAIN_METHODS
VALID_FINETUNE_TYPES: frozenset[str] = BUILTIN_FINETUNE_TYPES

_CONTRACT_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")


def _check_contract_slug(value: object, field_name: str) -> None:
    if not isinstance(value, str) or not _CONTRACT_SLUG_RE.fullmatch(value):
        raise ValueError(
            f"Invalid {field_name}: {value!r} (expected lowercase snake_case slug matching ^[a-z][a-z0-9_]{{1,63}}$)"
        )


def _canonical_json(data: object) -> bytes:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _check_sha256_or_none(value: str | None, field_name: str) -> None:
    if value is None:
        return
    if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError(f"{field_name} must be a 64-character lowercase hex sha256 or None")


@dataclass(frozen=True, kw_only=True)
class ModelRef:
    """Lightweight model pointer persisted inside candidate workspaces (`model/checkpoint_ref.json`)."""

    schema_version: int = 1
    model_id: str
    base_model: str
    base_revision: str = "main"
    format: ModelFormat = "hf_full_safetensors"
    blob_sha256: str | None = None
    blob_size_bytes: int = 0
    inference_protocol: InferenceProtocol = "jev_systemone"
    inference_config_path: str = "recipe/inference_layout.yaml"
    parent_model_ids: tuple[str, ...] = ()
    lineage_op: str = "seed"
    train_dataset_sha256: str | None = None
    slice_scores_summary: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if type(self.schema_version) is not int or self.schema_version != 1:
            raise ValueError("ModelRef.schema_version must be integer 1")
        if not isinstance(self.model_id, str) or not self.model_id.strip():
            raise ValueError("ModelRef.model_id must be a nonempty string")
        if not isinstance(self.base_model, str) or not self.base_model.strip():
            raise ValueError("ModelRef.base_model must be a nonempty string")
        if not isinstance(self.base_revision, str) or not self.base_revision.strip():
            raise ValueError("ModelRef.base_revision must be a nonempty string")
        _check_contract_slug(self.format, "ModelRef.format")
        _check_contract_slug(self.inference_protocol, "ModelRef.inference_protocol")
        _check_sha256_or_none(self.blob_sha256, "ModelRef.blob_sha256")
        _check_sha256_or_none(self.train_dataset_sha256, "ModelRef.train_dataset_sha256")
        if type(self.blob_size_bytes) is not int or self.blob_size_bytes < 0:
            raise ValueError("ModelRef.blob_size_bytes must be a nonnegative integer")
        parents = tuple(self.parent_model_ids)
        if any(not isinstance(pid, str) or not pid.strip() for pid in parents):
            raise ValueError("ModelRef.parent_model_ids entries must be nonempty strings")
        object.__setattr__(self, "parent_model_ids", parents)
        cleaned_scores: dict[str, float] = {}
        for key, val in dict(self.slice_scores_summary).items():
            if not isinstance(key, str) or not key.strip():
                raise ValueError("ModelRef.slice_scores_summary keys must be nonempty strings")
            if type(val) not in (int, float) or not math.isfinite(val):
                raise ValueError("ModelRef.slice_scores_summary values must be finite numbers")
            cleaned_scores[key] = float(val)
        object.__setattr__(self, "slice_scores_summary", cleaned_scores)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["parent_model_ids"] = list(self.parent_model_ids)
        return data

    def to_bytes(self) -> bytes:
        return (json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")

    @classmethod
    def from_dict(cls, mapping: dict) -> ModelRef:
        if not isinstance(mapping, dict):
            raise ValueError("ModelRef payload must be a JSON object")
        payload = dict(mapping)
        if "parent_model_ids" in payload and isinstance(payload["parent_model_ids"], list):
            payload["parent_model_ids"] = tuple(payload["parent_model_ids"])
        return cls(**payload)

    @classmethod
    def from_bytes(cls, content: bytes) -> ModelRef:
        return cls.from_dict(json.loads(content.decode("utf-8")))


@dataclass(frozen=True, kw_only=True)
class ModelCatalogEntry:
    """Immutable model lineage entry exposed through the read-only run catalog."""

    model_ref: ModelRef
    snapshot_id: str | None = None
    attempt_id: str | None = None
    promoted: bool = False
    val_metrics: dict[str, float] = field(default_factory=dict)
    recorded_at: float = 0.0

    def to_dict(self) -> dict:
        return dict(
            model_ref=self.model_ref.to_dict(),
            snapshot_id=self.snapshot_id,
            attempt_id=self.attempt_id,
            promoted=self.promoted,
            val_metrics=dict(self.val_metrics),
            recorded_at=self.recorded_at,
        )

    @classmethod
    def from_dict(cls, mapping: dict) -> ModelCatalogEntry:
        return cls(
            model_ref=ModelRef.from_dict(mapping["model_ref"]),
            snapshot_id=mapping.get("snapshot_id"),
            attempt_id=mapping.get("attempt_id"),
            promoted=bool(mapping.get("promoted", False)),
            val_metrics={k: float(v) for k, v in dict(mapping.get("val_metrics") or {}).items()},
            recorded_at=float(mapping.get("recorded_at", 0.0)),
        )


@dataclass(frozen=True, kw_only=True)
class TrainRecipeConfig:
    """Declarative training or weight-merging recipe consumed by a TrainerAdapter."""

    method: TrainMethod = "jev_ce_sft"
    finetune_type: FinetuneType = "full"
    learning_rate: float = 2.0e-5
    lr_scheduler: str = "cosine"
    warmup_ratio: float = 0.05
    global_batch_size: int = 64
    max_seq_len: int = 8192
    num_epochs: float = 1.0
    max_steps: int | None = None
    save_every_steps: int = 100
    early_stop_train_holdout_ratio: float = 0.0
    bf16: bool = True
    bidirectional_full_attn: bool = True
    layout_mode: str = "flex_twice"
    rl_group_size: int = 8
    rl_sft_replay_coef: float = 0.20
    rl_kl_ref_coef: float = 0.05
    merge_sources: tuple[tuple[str, float], ...] = ()
    ties_density: float = 0.5
    lora_rank: int = 16
    lora_alpha: int = 32
    extra_knobs: dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_contract_slug(self.method, "TrainRecipeConfig.method")
        _check_contract_slug(self.finetune_type, "TrainRecipeConfig.finetune_type")
        if self.method in ("linear_merge", "ties_merge"):
            if not self.merge_sources:
                raise ValueError(f"{self.method} requires nonempty merge_sources")
        if (
            type(self.learning_rate) not in (int, float)
            or self.learning_rate < 0
            or not math.isfinite(self.learning_rate)
        ):
            raise ValueError("learning_rate must be a finite nonnegative number")
        if type(self.global_batch_size) is not int or self.global_batch_size < 1:
            raise ValueError("global_batch_size must be a positive integer")
        if type(self.save_every_steps) is not int or self.save_every_steps < 1:
            raise ValueError("save_every_steps must be a positive integer")
        if not (0.0 <= self.early_stop_train_holdout_ratio < 0.5):
            raise ValueError("early_stop_train_holdout_ratio must be in [0.0, 0.5)")
        if not (0.0 < self.ties_density <= 1.0):
            raise ValueError("ties_density must be in (0.0, 1.0]")
        normalized_sources: list[tuple[str, float]] = []
        for entry in self.merge_sources:
            if not isinstance(entry, (tuple, list)) or len(entry) != 2:
                raise ValueError("Each merge_sources entry must be (model_or_blob_id, alpha)")
            src_id, alpha = entry
            if not isinstance(src_id, str) or not src_id.strip():
                raise ValueError("merge_sources identifier must be a nonempty string")
            if type(alpha) not in (int, float) or not math.isfinite(alpha):
                raise ValueError("merge_sources alpha must be finite (negative allowed for subtraction)")
            normalized_sources.append((src_id, float(alpha)))
        object.__setattr__(self, "merge_sources", tuple(normalized_sources))
        object.__setattr__(self, "extra_knobs", dict(self.extra_knobs))

    def to_dict(self) -> dict:
        payload = asdict(self)
        payload["merge_sources"] = [[src, alpha] for src, alpha in self.merge_sources]
        return payload

    @classmethod
    def from_dict(cls, mapping: dict) -> TrainRecipeConfig:
        payload = dict(mapping)
        if "merge_sources" in payload:
            payload["merge_sources"] = tuple((str(item[0]), float(item[1])) for item in payload["merge_sources"])
        return cls(**payload)

    def job_fingerprint(
        self,
        *,
        parent_identities: tuple[str, ...],
        dataset_sha256: str | None,
    ) -> str:
        """Deterministic resume key across parent model(s), clean dataset, and hyperparameters."""
        envelope = dict(
            schema_version=1,
            parents=list(parent_identities),
            dataset_sha256=dataset_sha256,
            recipe=self.to_dict(),
        )
        return hashlib.sha256(_canonical_json(envelope)).hexdigest()


@dataclass(frozen=True, kw_only=True)
class TrainingComputeUsage:
    """Observed accelerator compute consumption for one training or merge invocation."""

    gpu_seconds: float = 0.0
    train_steps: int = 0
    peak_vram_mb: float = 0.0
    device_count: int = 0

    def __post_init__(self) -> None:
        if type(self.gpu_seconds) not in (int, float) or not math.isfinite(self.gpu_seconds) or self.gpu_seconds < 0:
            raise ValueError("gpu_seconds must be a finite nonnegative number")
        if type(self.train_steps) is not int or self.train_steps < 0:
            raise ValueError("train_steps must be a nonnegative integer")
        if type(self.peak_vram_mb) not in (int, float) or not math.isfinite(self.peak_vram_mb) or self.peak_vram_mb < 0:
            raise ValueError("peak_vram_mb must be a finite nonnegative number")
        if type(self.device_count) is not int or self.device_count < 0:
            raise ValueError("device_count must be a nonnegative integer")
        object.__setattr__(self, "gpu_seconds", float(self.gpu_seconds))
        object.__setattr__(self, "peak_vram_mb", float(self.peak_vram_mb))

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True, kw_only=True)
class DecontaminationReceipt:
    """Audit record proving training data passed substrate decontamination."""

    checked_count: int
    removed_count: int
    kept_count: int
    removed_sample_ids: tuple[str, ...] = ()
    dataset_sha256: str
    ngram_size: int = 13

    def to_dict(self) -> dict:
        data = asdict(self)
        data["removed_sample_ids"] = list(self.removed_sample_ids)
        return data


@dataclass(frozen=True, kw_only=True)
class TrainResult:
    """Receipt returned to Optimize operators after managed training or weight merging."""

    model_ref: ModelRef
    job_fingerprint: str
    resumed_from_step: int = 0
    completed_steps: int = 0
    train_loss: float = 0.0
    early_stop_metric: float | None = None
    compute_usage: TrainingComputeUsage = field(default_factory=TrainingComputeUsage)
    decontamination: DecontaminationReceipt | None = None
    metrics: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return dict(
            model_ref=self.model_ref.to_dict(),
            job_fingerprint=self.job_fingerprint,
            resumed_from_step=self.resumed_from_step,
            completed_steps=self.completed_steps,
            train_loss=self.train_loss,
            early_stop_metric=self.early_stop_metric,
            compute_usage=self.compute_usage.to_dict(),
            decontamination=self.decontamination.to_dict() if self.decontamination else None,
            metrics=dict(self.metrics),
        )

    @classmethod
    def from_dict(cls, value: dict) -> TrainResult:
        data = dict(value)
        data["model_ref"] = ModelRef.from_dict(data["model_ref"])
        data["compute_usage"] = TrainingComputeUsage(**data["compute_usage"])
        receipt = data.get("decontamination")
        if receipt is not None:
            receipt = dict(receipt, removed_sample_ids=tuple(receipt["removed_sample_ids"]))
            data["decontamination"] = DecontaminationReceipt(**receipt)
        return cls(**data)


class ModelCatalogReadPort(Protocol):
    """Read-only view of historical models registered in the current run."""

    def list_entries(self, *, promoted_only: bool = False) -> tuple[ModelCatalogEntry, ...]:
        ...

    def get(self, model_id: str) -> ModelCatalogEntry | None:
        ...

    def get_by_snapshot(self, snapshot_id: str) -> ModelCatalogEntry | None:
        ...

    def select_complementary(self, slice_keys: tuple[str, ...], *, top_k: int = 2) -> tuple[ModelCatalogEntry, ...]:
        ...

    def resolve_blob_path(self, blob_sha256: str) -> Path:
        ...


class TrainerPort(Protocol):
    """Managed training & weight-merging capability injected into OperatorContext."""

    def train(
        self,
        *,
        parent_ref: ModelRef,
        records: list[dict],
        recipe_config: TrainRecipeConfig,
        output_model_id: str,
        slice_scores_hint: dict[str, float] | None = None,
    ) -> TrainResult:
        ...

    def merge(
        self,
        *,
        parent_refs: tuple[ModelRef, ...],
        recipe_config: TrainRecipeConfig,
        output_model_id: str,
        slice_scores_hint: dict[str, float] | None = None,
    ) -> TrainResult:
        ...
