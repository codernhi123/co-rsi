"""Multi-turn online/semi-online RL trainer bridge enforcing Rule 5 prefix-faithful rollout loss."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from corsi.contracts.model_rsi import (
    DecontaminationReceipt,
    ModelRef,
    TrainingComputeUsage,
    TrainRecipeConfig,
    TrainResult,
)
from corsi.kernel.checkpoint.training import CheckpointJournal
from corsi.substrate.configuration import fields, integer, text

from .base import TrainerAdapter, UnsupportedTrainingKnobError


def prepare_prefix_faithful_rollout_groups(records: list[dict]) -> list[dict]:
    """Validate cross-turn `tok_prefix` continuity and compute rollout-level token-mean advantages.

    Aligns with Agent Lightning v1.0 when `rollout_id` is supplied:
    - Multiple split segments from the same `rollout_id` share one rollout reward in the
      group baseline (avoiding advantage bias from dynamic sample splitting).
    - `per_token_loss_weight` normalizes by total completion tokens across the whole rollout.
    """
    grouped: dict[str, list[dict]] = {}
    for idx, row in enumerate(records):
        if row.get("prefix_continuity_valid") is False:
            raise ValueError(
                f"Rollout record {row.get('sample_id', idx)!r} failed ModelGateway tok_prefix continuity check; "
                "refusing re-tokenized multi-turn gradient update"
            )
        prompt_ids = row.get("prompt_token_ids")
        comp_ids = row.get("completion_token_ids")
        if not isinstance(prompt_ids, list) or not isinstance(comp_ids, list) or not comp_ids:
            raise ValueError(
                f"Rollout record {row.get('sample_id', idx)!r} lacks lossless prompt_token_ids/completion_token_ids"
            )
        group_key = str(row.get("task_id") or row.get("group_id") or f"group-{idx}")
        grouped.setdefault(group_key, []).append((idx, row))

    prepared: list[dict] = []
    for group_key, indexed_items in grouped.items():
        # Preserve legacy 1-record-per-rollout semantics unless `rollout_id` explicitly links split turns.
        rollouts: dict[str, list[dict]] = {}
        for idx, item in indexed_items:
            rid = str(item.get("rollout_id") or f"row-{idx}")
            rollouts.setdefault(rid, []).append(item)

        rollout_ids = list(rollouts.keys())
        rollout_rewards = [float((rollouts.get(rid) or [{}])[0].get("reward", 0.0)) for rid in rollout_ids]
        mean_r = sum(rollout_rewards) / len(rollout_rewards)
        var_r = sum((r - mean_r) ** 2 for r in rollout_rewards) / max(1, len(rollout_rewards))
        std_r = math.sqrt(var_r + 1e-6)

        for rid, reward in zip(rollout_ids, rollout_rewards, strict=False):
            segs = rollouts.get(rid, [])
            total_comp_len = max(1, sum(len(seg["completion_token_ids"]) for seg in segs))
            advantage = (reward - mean_r) / std_r if len(rollout_ids) > 1 else reward
            for seg in segs:
                prepared.append(
                    dict(
                        group_id=group_key,
                        rollout_id=rid,
                        session_id=seg.get("session_id", group_key),
                        prompt_token_ids=list(seg["prompt_token_ids"]),
                        completion_token_ids=list(seg["completion_token_ids"]),
                        completion_logprobs=seg.get("completion_logprobs"),
                        reward=reward,
                        advantage=advantage,
                        # Rollout-level token-mean weight prevents multi-turn length & split bias.
                        per_token_loss_weight=1.0 / total_comp_len,
                    )
                )
    return prepared


class VerlAgentRLTrainerAdapter(TrainerAdapter):
    """Bridge for multi-step agentic GRPO (`verl` / `openjiuwen.agent_evolving.agent_rl`)."""

    backend_name = "verl_agent_rl"
    supported_methods = frozenset({"agentic_grpo"})
    supported_finetune_types = frozenset({"full", "lora"})
    supported_extra_knobs = frozenset({"runner_command", "tis_clip_max"})
    unsupported_nondefault_fields = ()

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir: Path) -> dict:
        cfg = fields(
            config,
            dict(
                runner_command=None,
                devices=[0],
                save_every_steps=25,
                keep_rejected_blobs_for_merge=2,
            ),
            ("blob_store_dir",),
        )
        cfg["blob_store_dir"] = str((Path(base_dir) / text(cfg["blob_store_dir"], "blob_store_dir")).resolve())
        if cfg["runner_command"] is not None:
            if not isinstance(cfg["runner_command"], list) or any(
                not isinstance(x, str) for x in cfg["runner_command"]
            ):
                raise ValueError("runner_command must be a list of command arguments")
        integer(cfg["save_every_steps"], "save_every_steps", 1)
        integer(cfg["keep_rejected_blobs_for_merge"], "keep_rejected_blobs_for_merge", 0)
        return cfg

    def __init__(
        self,
        *,
        blob_store_dir: str,
        runner_command: list[str] | None = None,
        devices: list[int] | None = None,
        save_every_steps: int = 25,
        keep_rejected_blobs_for_merge: int = 2,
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
        self.runner_command = list(runner_command) if runner_command else None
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
        rollouts = prepare_prefix_faithful_rollout_groups(train_records)
        work_dir = journal.root / "verl_workspace"
        out_dir = work_dir / "checkpoint_out"
        work_dir.mkdir(parents=True, exist_ok=True)
        out_dir.mkdir(parents=True, exist_ok=True)

        batch_path = work_dir / "prefix_faithful_rollouts.jsonl"
        batch_path.write_text(
            "\n".join(json.dumps(r, sort_keys=True) for r in rollouts) + "\n",
            encoding="utf-8",
        )
        manifest_path = work_dir / "verl_job.json"
        manifest_path.write_text(
            json.dumps(
                dict(
                    base_model=parent_ref.base_model,
                    parent_blob_sha256=parent_ref.blob_sha256,
                    blob_store_dir=str(self.blob_store.root),
                    rollouts_path=str(batch_path),
                    output_dir=str(out_dir),
                    recipe=recipe_config.to_dict(),
                    resumed_from_step=resumed_from_step,
                ),
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )

        t0 = time.monotonic()
        cmd = list(recipe_config.extra_knobs.get("runner_command") or self.runner_command or [])
        if not cmd:
            raise RuntimeError(
                "VerlAgentRLTrainerAdapter requires `runner_command` pointing to the verl/agent_rl launcher"
            )
        proc = subprocess.run(
            [*cmd, str(manifest_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"verl agent RL runner failed (exit {proc.returncode}): {proc.stderr[-500:]}")
        elapsed_s = max(0.01, time.monotonic() - t0)

        staging = Path(tempfile.mkdtemp(prefix="verl-out-", dir=str(self.blob_store.staging_dir)))
        runner_metrics: dict = {}
        metrics_file = out_dir / "train_metrics.json"
        if metrics_file.is_file():
            try:
                loaded_metrics = json.loads(metrics_file.read_text(encoding="utf-8"))
                if isinstance(loaded_metrics, dict):
                    runner_metrics = loaded_metrics
            except (OSError, json.JSONDecodeError):
                runner_metrics = {}
        try:
            files_copied = 0
            for item in out_dir.iterdir():
                if item.is_file() and item.name != "train_metrics.json":
                    shutil.copy2(item, staging / item.name)
                    files_copied += 1
            if files_copied == 0:
                raise RuntimeError("verl runner produced no checkpoint files in output_dir")
            blob_sha, blob_bytes = self.blob_store.put_directory(staging)
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        steps = int(runner_metrics.get("completed_steps") or recipe_config.max_steps or 1)
        train_loss = float(runner_metrics.get("train_loss", 0.0))
        peak_vram_mb = float(runner_metrics.get("peak_vram_mb", 0.0))
        journal.mark_completed(steps, blob_sha)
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
            lineage_op="agentic_grpo",
            train_dataset_sha256=dataset_sha256,
            slice_scores_summary=dict(slice_scores_hint or parent_ref.slice_scores_summary),
        )
        extra_metrics = {}
        for key, value in runner_metrics.items():
            if key not in ("completed_steps", "train_loss", "peak_vram_mb") and isinstance(value, (int, float)):
                extra_metrics[str(key)] = float(value)
        return TrainResult(
            model_ref=out_ref,
            job_fingerprint=job_fingerprint,
            resumed_from_step=resumed_from_step,
            completed_steps=steps,
            train_loss=train_loss,
            compute_usage=TrainingComputeUsage(
                gpu_seconds=elapsed_s * max(1, len(self.devices)),
                train_steps=steps,
                peak_vram_mb=peak_vram_mb,
                device_count=len(self.devices),
            ),
            decontamination=decontamination_receipt,
            metrics=dict(rollout_count=float(len(rollouts)), **extra_metrics),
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
        raise UnsupportedTrainingKnobError("VerlAgentRLTrainerAdapter does not implement weight-space merging")
