# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Unit tests for open slug contracts in corsi.contracts.model_rsi."""

from __future__ import annotations

import pytest

from corsi.adapters.trainer import LLaMAFactoryTrainerAdapter, UnsupportedTrainingKnobError
from corsi.adapters.trainer.base import TrainerAdapter
from corsi.contracts.model_rsi import (
    BUILTIN_FINETUNE_TYPES,
    BUILTIN_INFERENCE_PROTOCOLS,
    BUILTIN_MODEL_FORMATS,
    BUILTIN_TRAIN_METHODS,
    VALID_FINETUNE_TYPES,
    VALID_INFERENCE_PROTOCOLS,
    VALID_MODEL_FORMATS,
    VALID_TRAIN_METHODS,
    ModelRef,
    TrainingComputeUsage,
    TrainRecipeConfig,
    TrainResult,
)
from tests.support.mock_trainer import MockTrainerAdapter


def test_builtin_constant_aliases_preserved() -> None:
    assert BUILTIN_MODEL_FORMATS == VALID_MODEL_FORMATS
    assert BUILTIN_INFERENCE_PROTOCOLS == VALID_INFERENCE_PROTOCOLS
    assert BUILTIN_TRAIN_METHODS == VALID_TRAIN_METHODS
    assert BUILTIN_FINETUNE_TYPES == VALID_FINETUNE_TYPES
    assert {"hf_full_safetensors", "peft_lora", "gguf", "portable_json_weights"} <= VALID_MODEL_FORMATS
    assert {"jev_systemone", "openai_chat", "openai_responses"} <= VALID_INFERENCE_PROTOCOLS
    assert {"causal_sft", "agentic_grpo", "linear_merge"} <= VALID_TRAIN_METHODS
    assert {"full", "lora", "merge_only"} <= VALID_FINETUNE_TYPES


def test_model_ref_and_train_recipe_accept_custom_slugs_and_round_trip() -> None:
    ref = ModelRef(
        model_id="conv-ckpt-1",
        base_model="Qwen/Qwen3-4B",
        format="peft_lora_adapter",
        inference_protocol="vllm_openai",
    )
    decoded_ref = ModelRef.from_bytes(ref.to_bytes())
    assert decoded_ref == ref

    recipe = TrainRecipeConfig(
        method="conv_grpo",
        finetune_type="qlora",
        extra_knobs={"group_size": 4},
    )
    decoded_recipe = TrainRecipeConfig.from_dict(recipe.to_dict())
    assert decoded_recipe == recipe


@pytest.mark.parametrize(
    "bad_slug",
    ["", "   ", "a", "UPPER", "bad/slug", "bad-slug", "123_abc", "a" * 65, 123, None],
)
def test_model_ref_and_train_recipe_reject_invalid_slugs(bad_slug: object) -> None:
    with pytest.raises(ValueError, match="ModelRef.format"):
        ModelRef(model_id="m1", base_model="b1", format=bad_slug)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="ModelRef.inference_protocol"):
        ModelRef(model_id="m1", base_model="b1", inference_protocol=bad_slug)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="TrainRecipeConfig.method"):
        TrainRecipeConfig(method=bad_slug)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="TrainRecipeConfig.finetune_type"):
        TrainRecipeConfig(finetune_type=bad_slug)  # type: ignore[arg-type]


def test_builtin_trainers_still_reject_unknown_custom_method_and_finetune(tmp_path) -> None:
    lf_trainer = LLaMAFactoryTrainerAdapter(blob_store_dir=str(tmp_path / "lf_blobs"))
    with pytest.raises(UnsupportedTrainingKnobError, match="does not support method"):
        lf_trainer.validate_recipe_capabilities(TrainRecipeConfig(method="conv_grpo"))
    with pytest.raises(UnsupportedTrainingKnobError, match="does not support finetune_type"):
        lf_trainer.validate_recipe_capabilities(TrainRecipeConfig(method="causal_sft", finetune_type="qlora"))

    mock_trainer = MockTrainerAdapter(blob_store_dir=str(tmp_path / "mock_blobs"))
    with pytest.raises(UnsupportedTrainingKnobError, match="does not support method"):
        mock_trainer.validate_recipe_capabilities(TrainRecipeConfig(method="conv_grpo"))


def test_custom_trainer_adapter_end_to_end_with_blob_store_and_journal(tmp_path) -> None:
    class CustomConvTrainer(TrainerAdapter):
        backend_name = "custom_conv_trainer"
        supported_methods = frozenset({"convrsi_dpo"})
        supported_finetune_types = frozenset({"adapter_prefix"})
        supported_extra_knobs = frozenset({"beta"})

        def _execute_train(
            self,
            *,
            parent_ref,
            train_records,
            early_stop_records,
            recipe_config,
            output_model_id,
            job_fingerprint,
            journal,
            resumed_from_step,
            resume_payload,
            dataset_sha256,
            decontamination_receipt,
            slice_scores_hint,
        ):
            staging = tmp_path / "staging_weights"
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "weights.bin").write_bytes(b"convrsi-weights-v1")
            blob_sha, blob_bytes = self.blob_store.put_directory(staging)
            journal.save_step(1, {"beta": recipe_config.extra_knobs.get("beta", 0.1)})
            journal.mark_completed(1, blob_sha)
            out_ref = ModelRef(
                model_id=output_model_id,
                base_model=parent_ref.base_model,
                format="custom_gguf_q4",
                inference_protocol="custom_grpc_chat",
                blob_sha256=blob_sha,
                blob_size_bytes=blob_bytes,
                parent_model_ids=(parent_ref.model_id,),
                lineage_op=recipe_config.method,
                train_dataset_sha256=dataset_sha256,
            )
            return TrainResult(
                model_ref=out_ref,
                job_fingerprint=job_fingerprint,
                completed_steps=1,
                train_loss=0.12,
                compute_usage=TrainingComputeUsage(gpu_seconds=1.5, train_steps=1, peak_vram_mb=512.0, device_count=1),
                metrics={"beta": float(recipe_config.extra_knobs.get("beta", 0.1))},
            )

        def _execute_merge(self, *, parent_refs, recipe_config, output_model_id, job_fingerprint, slice_scores_hint):
            raise NotImplementedError

    adapter = CustomConvTrainer(blob_store_dir=str(tmp_path / "blobs"))
    seed_ref = ModelRef(
        model_id="seed-0",
        base_model="Qwen/Qwen3-4B",
        format="custom_gguf_q4",
        inference_protocol="custom_grpc_chat",
    )
    recipe = TrainRecipeConfig(
        method="convrsi_dpo",
        finetune_type="adapter_prefix",
        extra_knobs={"beta": 0.25},
    )
    result = adapter.train(
        parent_ref=seed_ref,
        records=[{"prompt": "hi", "response": "hello"}],
        recipe_config=recipe,
        output_model_id="conv-ckpt-1",
    )
    assert result.job_fingerprint
    assert result.model_ref.format == "custom_gguf_q4"
    assert result.model_ref.inference_protocol == "custom_grpc_chat"
    assert result.metrics == {"beta": 0.25}

    resolved_dir = adapter.blob_store.resolve(result.model_ref.blob_sha256, verify=True)
    assert (resolved_dir / "weights.bin").read_bytes() == b"convrsi-weights-v1"

    bad_recipe = TrainRecipeConfig(
        method="convrsi_dpo",
        finetune_type="adapter_prefix",
        extra_knobs={"unknown_flag": 1},
    )
    with pytest.raises(UnsupportedTrainingKnobError, match="unknown_flag"):
        adapter.train(
            parent_ref=seed_ref,
            records=[{"prompt": "hi", "response": "hello"}],
            recipe_config=bad_recipe,
            output_model_id="conv-ckpt-bad",
        )
