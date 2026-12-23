"""Managed LLaMA-Factory CLI/YAML bridge for causal SFT and DPO finetuning."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import yaml

from corsi.contracts.model_rsi import (
    DecontaminationReceipt,
    ModelRef,
    TrainingComputeUsage,
    TrainRecipeConfig,
    TrainResult,
)
from corsi.kernel.checkpoint.training import CheckpointJournal, latest_numbered_checkpoint
from corsi.substrate.configuration import fields, integer, text

from .base import TrainerAdapter, UnsupportedTrainingKnobError


class LLaMAFactoryTrainerAdapter(TrainerAdapter):
    """Bridge to `llamafactory-cli train` with fail-fast knob checks and checkpoint resume."""

    backend_name = "llamafactory"
    supported_methods = frozenset({"causal_sft", "causal_dpo"})
    supported_finetune_types = frozenset({"full", "lora"})
    supported_extra_knobs = frozenset({"template", "lora_target", "gradient_accumulation_steps"})
    # Fail-fast: LLaMA-Factory causal training does not implement JEV candidate RL knobs.
    unsupported_nondefault_fields = ("rl_group_size", "early_stop_train_holdout_ratio")

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir: Path) -> dict:
        cfg = fields(
            config,
            dict(
                cli_executable="llamafactory-cli",
                template="qwen",
                devices=[0],
                save_every_steps=100,
                keep_rejected_blobs_for_merge=3,
            ),
            ("blob_store_dir",),
        )
        cfg["blob_store_dir"] = str((Path(base_dir) / text(cfg["blob_store_dir"], "blob_store_dir")).resolve())
        text(cfg["cli_executable"], "cli_executable")
        text(cfg["template"], "template")
        integer(cfg["save_every_steps"], "save_every_steps", 1)
        integer(cfg["keep_rejected_blobs_for_merge"], "keep_rejected_blobs_for_merge", 0)
        return cfg

    def __init__(
        self,
        *,
        blob_store_dir: str,
        cli_executable: str = "llamafactory-cli",
        template: str = "qwen",
        devices: list[int] | None = None,
        save_every_steps: int = 100,
        keep_rejected_blobs_for_merge: int = 3,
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
        self.cli_executable = cli_executable
        self.template = template
        self.devices = list(devices if devices is not None else [0])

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
        work_dir = journal.root / "lf_workspace"
        data_dir = work_dir / "data"
        out_dir = work_dir / "output"
        data_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)

        dataset_file = data_dir / "train_clean.json"
        dataset_file.write_text(json.dumps(train_records, ensure_ascii=False, indent=2), encoding="utf-8")
        dataset_info = {
            "corsi_clean_train": {
                "file_name": "train_clean.json",
                "formatting": "sharegpt" if "messages" in train_records[0] else "alpaca",
            }
        }
        (data_dir / "dataset_info.json").write_text(json.dumps(dataset_info, indent=2), encoding="utf-8")

        accumulation = recipe_config.extra_knobs.get("gradient_accumulation_steps", 1)
        integer(accumulation, "gradient_accumulation_steps", 1)
        replicas = max(1, len(self.devices))
        batch, remainder = divmod(recipe_config.global_batch_size, replicas * accumulation)
        if remainder or not batch:
            raise ValueError("global_batch_size must be divisible by devices times gradient accumulation")

        model_path = (
            str(self.blob_store.resolve(parent_ref.blob_sha256))
            if parent_ref.blob_sha256 and parent_ref.format == "hf_full_safetensors"
            else parent_ref.base_model
        )
        lf_config = dict(
            model_name_or_path=model_path,
            stage="dpo" if recipe_config.method == "causal_dpo" else "sft",
            do_train=True,
            finetuning_type=recipe_config.finetune_type,
            template=str(recipe_config.extra_knobs.get("template", self.template)),
            dataset_dir=str(data_dir),
            dataset="corsi_clean_train",
            cutoff_len=recipe_config.max_seq_len,
            learning_rate=recipe_config.learning_rate,
            per_device_train_batch_size=batch,
            gradient_accumulation_steps=accumulation,
            num_train_epochs=recipe_config.num_epochs,
            lr_scheduler_type=recipe_config.lr_scheduler,
            warmup_ratio=recipe_config.warmup_ratio,
            bf16=recipe_config.bf16,
            save_steps=recipe_config.save_every_steps,
            output_dir=str(out_dir),
            overwrite_output_dir=resumed_from_step == 0,
        )
        if recipe_config.max_steps is not None:
            lf_config["max_steps"] = recipe_config.max_steps
        if parent_ref.base_revision:
            lf_config["model_revision"] = parent_ref.base_revision
        if parent_ref.format == "peft_lora" and parent_ref.blob_sha256:
            if recipe_config.finetune_type != "lora":
                raise ValueError("Full training from a PEFT parent requires a merged checkpoint")
            lf_config["adapter_name_or_path"] = str(self.blob_store.resolve(parent_ref.blob_sha256, verify=True))
        if recipe_config.finetune_type == "lora":
            lf_config.update(
                lora_rank=recipe_config.lora_rank,
                lora_alpha=recipe_config.lora_alpha,
                lora_target=str(recipe_config.extra_knobs.get("lora_target", "all")),
            )
        resume_dir = latest_numbered_checkpoint(out_dir)
        if resume_dir is not None:
            resumed_from_step = int(resume_dir.name.removeprefix("checkpoint-"))
            lf_config.update(
                resume_from_checkpoint=str(resume_dir),
                overwrite_output_dir=False,
            )

        yaml_path = work_dir / "train_config.yaml"
        yaml_path.write_text(yaml.safe_dump(lf_config, sort_keys=True), encoding="utf-8")

        t0 = time.monotonic()
        proc = subprocess.run(
            [self.cli_executable, "train", str(yaml_path)],
            capture_output=True,
            env=dict(os.environ, CUDA_VISIBLE_DEVICES=",".join(map(str, self.devices))),
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"LLaMA-Factory training failed (exit {proc.returncode}): {proc.stderr[-500:]}")
        elapsed_s = max(0.01, time.monotonic() - t0)

        staging = Path(tempfile.mkdtemp(prefix="lf-out-", dir=str(self.blob_store.staging_dir)))
        try:
            for item in out_dir.iterdir():
                if item.name.startswith("checkpoint-"):
                    continue
                if item.is_file():
                    shutil.copy2(item, staging / item.name)
            if not any(staging.glob("*.safetensors")) and not any(staging.glob("*.bin")):
                raise RuntimeError("LLaMA-Factory produced no weight files")
            blob_sha, blob_bytes = self.blob_store.put_directory(staging)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        state_path = out_dir / "trainer_state.json"
        state = json.loads(state_path.read_text()) if state_path.is_file() else {}
        completed_steps = int(state.get("global_step", recipe_config.max_steps or 0))
        journal.mark_completed(completed_steps, blob_sha)
        out_fmt = "peft_lora" if recipe_config.finetune_type == "lora" else "hf_full_safetensors"
        out_ref = ModelRef(
            model_id=output_model_id,
            base_model=parent_ref.base_model,
            base_revision=parent_ref.base_revision,
            format=out_fmt,  # type: ignore[arg-type]
            blob_sha256=blob_sha,
            blob_size_bytes=blob_bytes,
            inference_protocol="openai_chat",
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
            completed_steps=completed_steps,
            train_loss=0.0,
            compute_usage=TrainingComputeUsage(
                gpu_seconds=elapsed_s * len(self.devices),
                train_steps=max(0, completed_steps - resumed_from_step),
                peak_vram_mb=0.0,
                device_count=len(self.devices),
            ),
            decontamination=decontamination_receipt,
        )

    @staticmethod
    def _execute_merge(
        *,
        parent_refs: tuple[ModelRef, ...],
        recipe_config: TrainRecipeConfig,
        output_model_id: str,
        job_fingerprint: str,
        slice_scores_hint: dict[str, float] | None,
    ) -> TrainResult:
        raise UnsupportedTrainingKnobError(
            "LLaMAFactoryTrainerAdapter does not implement weight-space merging; use JevDecisionTrainerAdapter"
        )
