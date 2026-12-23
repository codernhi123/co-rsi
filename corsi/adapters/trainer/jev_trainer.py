"""System-1 JEV decision trainer supporting portable CPU gradients & GPU Qwen3.5-4B training."""

from __future__ import annotations

import gc
import hashlib
import json
import logging
import math
import re
import shutil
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
from corsi.kernel.dispatch.worker import RecoverableExecutionError
from corsi.substrate.configuration import ConfigurationError, fields, integer, text

from .base import (
    TrainerAdapter,
    linear_merge_tensors,
    ties_merge_tensors,
)

_WORD_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")


def hash_decision_features(
    prompt: str,
    candidate_text: str,
    category: str = "general",
    *,
    feature_dim: int = 256,
) -> list[tuple[int, float]]:
    """Deterministic sparse feature projection for portable System-1 decision scoring."""
    p_tokens = _WORD_RE.findall(prompt.lower())
    c_tokens = _WORD_RE.findall(candidate_text.lower())
    counts: dict[int, float] = {}

    def bump(key: str, weight: float = 1.0) -> None:
        digest = hashlib.md5(key.encode("utf-8")).digest()
        bucket = int.from_bytes(digest[:4], "little") % feature_dim
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        counts[bucket] = counts.get(bucket, 0.0) + sign * weight

    bump(f"cat:{category}:cand:{' '.join(c_tokens[:6])}", 1.5)
    for c_tok in c_tokens[:16]:
        bump(f"cand:{c_tok}", 1.0)
        bump(f"cat_cand:{category}:{c_tok}", 1.2)
    p_set = set(p_tokens[:64])
    for c_tok in c_tokens[:16]:
        if c_tok in p_set:
            bump(f"match:{category}:{c_tok}", 2.0)
        else:
            bump(f"unmatched:{category}:{c_tok}", 0.5)
    for p_tok in p_tokens[:32]:
        for c_tok in c_tokens[:8]:
            bump(f"cross:{p_tok}:{c_tok}", 0.6)

    norm = math.sqrt(sum(v * v for v in counts.values())) or 1.0
    return sorted((idx, val / norm) for idx, val in counts.items())


def softmax_probs(logits: list[float], temperature: float = 1.0) -> list[float]:
    temp = max(1e-4, float(temperature))
    scaled = [x / temp for x in logits]
    m = max(scaled)
    exps = [math.exp(max(-60.0, min(60.0, x - m))) for x in scaled]
    total = sum(exps) or 1.0
    return [e / total for e in exps]


def score_portable_sample(
    weights: dict[str, object],
    sample: dict,
    *,
    temperature: float = 1.0,
    layout_mode: str = "standard",
) -> list[float]:
    w_vec: list[float] = list(weights["w"])
    option_bias: list[float] = list(weights.get("option_bias", [0.0] * 10))
    feature_dim = len(w_vec)
    prompt = str(sample.get("prompt") or sample.get("question") or "")
    if layout_mode == "flex_twice":
        prompt = f"{prompt}\n[Re-read Context]\n{prompt}"
    category = str(sample.get("category") or sample.get("slice_key") or "general")
    candidates = list(sample.get("candidates") or ["A", "B", "C", "D"])
    logits: list[float] = []
    for idx, cand in enumerate(candidates):
        feats = hash_decision_features(prompt, str(cand), category, feature_dim=feature_dim)
        dot = sum(w_vec[f_idx] * f_val for f_idx, f_val in feats)
        bias = option_bias[idx] if idx < len(option_bias) else 0.0
        logits.append(dot + bias)
    return softmax_probs(logits, temperature=temperature)


def _target_distribution(sample: dict, num_candidates: int) -> list[float]:
    raw_probs = sample.get("target_probs")
    if isinstance(raw_probs, list) and len(raw_probs) == num_candidates:
        vals = [max(0.0, float(p)) for p in raw_probs]
        s = sum(vals)
        if s > 0:
            return [v / s for v in vals]
    gold = int(sample.get("gold_index", 0)) % max(1, num_candidates)
    smooth = 0.02 / max(1, num_candidates)
    dist = [smooth] * num_candidates
    dist[gold] += 1.0 - smooth * num_candidates
    return dist


def _kl_divergence(target_q: list[float], pred_p: list[float]) -> float:
    eps = 1e-8
    total = 0.0
    for q, p in zip(target_q, pred_p, strict=False):
        if q > 0:
            total += q * math.log(max(q, eps) / max(p, eps))
    return total


class JevDecisionTrainerAdapter(TrainerAdapter):
    """Primary System-1 decision trainer supporting `jev_ce_sft`, `jev_candidate_rl`, and weight merges.

    Supports two execution backends:
    - `portable_jev`: pure-Python/CPU differentiable feature-hashed decision head for offline & CI verification.
    - `hf_qwen35_jev`: PyTorch + HuggingFace `Qwen3.5-4B` bidirectional-prompt single-token decision trainer
      for GPU nodes (activated when `engine='hf_qwen35_jev'`).
    """

    backend_name = "jev_trainer"
    supported_methods = frozenset({"jev_ce_sft", "jev_candidate_rl", "linear_merge", "ties_merge"})
    supported_finetune_types = frozenset({"full", "lora", "merge_only"})
    supported_extra_knobs = frozenset({"feature_dim", "weight_decay", "simulate_crash_at_step"})
    unsupported_nondefault_fields = ()

    @classmethod
    def normalize_config(cls, config: dict, *, base_dir: Path) -> dict:
        cfg = fields(
            config,
            dict(
                engine="portable_jev",
                data_pool_dir=None,
                decontamination_index=None,
                devices=[0],
                precision="bf16",
                feature_dim=256,
                save_every_steps=50,
                keep_rejected_blobs_for_merge=3,
            ),
            ("blob_store_dir",),
        )
        base = Path(base_dir)
        cfg["blob_store_dir"] = str((base / text(cfg["blob_store_dir"], "blob_store_dir")).resolve())
        if cfg["data_pool_dir"] is not None:
            cfg["data_pool_dir"] = str((base / text(cfg["data_pool_dir"], "data_pool_dir")).resolve())
        if cfg["decontamination_index"] is not None:
            cfg["decontamination_index"] = str(
                (base / text(cfg["decontamination_index"], "decontamination_index")).resolve()
            )
        if cfg["engine"] not in ("portable_jev", "hf_qwen35_jev"):
            raise ConfigurationError("engine", "Expected 'portable_jev' or 'hf_qwen35_jev'")
        if cfg["precision"] not in ("bf16", "fp16", "fp32"):
            raise ConfigurationError("precision", "Expected 'bf16', 'fp16', or 'fp32'")
        if not isinstance(cfg["devices"], list) or any(type(d) is not int for d in cfg["devices"]):
            raise ConfigurationError("devices", "Expected list of integer device indices")
        integer(cfg["feature_dim"], "feature_dim", 16)
        integer(cfg["save_every_steps"], "save_every_steps", 1)
        integer(cfg["keep_rejected_blobs_for_merge"], "keep_rejected_blobs_for_merge", 0)
        return cfg

    def __init__(
        self,
        *,
        blob_store_dir: str,
        engine: str = "portable_jev",
        data_pool_dir: str | None = None,
        decontamination_index: str | None = None,
        devices: list[int] | None = None,
        precision: str = "bf16",
        feature_dim: int = 256,
        save_every_steps: int = 50,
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
        self.engine = engine
        self.data_pool_dir = data_pool_dir
        self.decontamination_index = decontamination_index
        self.devices = list(devices if devices is not None else [0])
        self.precision = precision
        self.feature_dim = int(feature_dim)

    @staticmethod
    def _default_portable_weights(feature_dim: int) -> dict[str, object]:
        return dict(
            schema_version=1,
            engine="portable_jev",
            feature_dim=feature_dim,
            w=[0.0] * feature_dim,
            option_bias=[0.0] * 10,
        )

    def _load_portable_weights(self, ref: ModelRef, feature_dim: int) -> dict[str, object]:
        if ref.blob_sha256 is None:
            return self._default_portable_weights(feature_dim)
        slot = self.blob_store.resolve(ref.blob_sha256)
        weights_file = slot / "weights.json"
        if not weights_file.is_file():
            return self._default_portable_weights(feature_dim)
        loaded = json.loads(weights_file.read_text(encoding="utf-8"))
        if len(loaded.get("w", ())) != feature_dim:
            old_w = list(loaded.get("w", ()))
            resized = (old_w + [0.0] * feature_dim)[:feature_dim]
            loaded["w"] = resized
            loaded["feature_dim"] = feature_dim
        return loaded

    def _publish_portable_weights(self, weights: dict[str, object]) -> tuple[str, int]:
        temp_dir = Path(tempfile.mkdtemp(prefix="jev-out-", dir=str(self.blob_store.staging_dir)))
        try:
            (temp_dir / "weights.json").write_text(json.dumps(weights, sort_keys=True), encoding="utf-8")
            return self.blob_store.put_directory(temp_dir)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    @staticmethod
    def _evaluate_monitor_loss(
        weights: dict[str, object],
        samples: list[dict],
        layout_mode: str,
    ) -> tuple[float, float]:
        if not samples:
            return 0.0, 0.0
        total_kl = 0.0
        correct = 0
        for row in samples:
            cands = list(row.get("candidates") or ["A", "B", "C", "D"])
            probs = score_portable_sample(weights, row, layout_mode=layout_mode)
            target_q = _target_distribution(row, len(cands))
            total_kl += _kl_divergence(target_q, probs)
            pred_idx = max(range(len(probs)), key=probs.__getitem__)
            gold_idx = max(range(len(target_q)), key=target_q.__getitem__)
            if pred_idx == gold_idx:
                correct += 1
        return total_kl / len(samples), correct / len(samples)

    def _train_portable(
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
        fdim = int(recipe_config.extra_knobs.get("feature_dim", self.feature_dim))
        weight_decay = float(recipe_config.extra_knobs.get("weight_decay", 1e-4))
        crash_step = recipe_config.extra_knobs.get("simulate_crash_at_step")

        ref_weights = self._load_portable_weights(parent_ref, fdim)
        if resume_payload and "weights" in resume_payload:
            cur_weights = json.loads(json.dumps(resume_payload["weights"]))
        else:
            cur_weights = json.loads(json.dumps(ref_weights))

        w_vec: list[float] = list(cur_weights["w"])
        ref_w: list[float] = list(ref_weights["w"])
        bias_vec: list[float] = list(cur_weights.get("option_bias", [0.0] * 10))

        batch_size = max(1, min(len(train_records), recipe_config.global_batch_size))
        steps_per_epoch = max(1, math.ceil(len(train_records) / batch_size))
        total_steps = int(
            recipe_config.max_steps
            if recipe_config.max_steps is not None
            else max(1, round(steps_per_epoch * recipe_config.num_epochs))
        )
        # Scale portable linear step size cleanly from transformer-scale LR (e.g. 2e-5 -> ~0.35)
        eff_lr = (
            recipe_config.learning_rate * 15000.0 if recipe_config.learning_rate < 1e-2 else recipe_config.learning_rate
        )
        eff_lr = min(2.0, max(1e-4, eff_lr))

        best_monitor_acc = -1.0
        best_weights_snapshot: dict[str, object] | None = None
        last_loss = 0.0
        executed_steps = 0

        for step in range(resumed_from_step + 1, total_steps + 1):
            start_idx = ((step - 1) * batch_size) % len(train_records)
            batch = [train_records[(start_idx + offset) % len(train_records)] for offset in range(batch_size)]
            grad_w = [0.0] * fdim
            grad_b = [0.0] * len(bias_vec)
            step_loss = 0.0

            for sample in batch:
                cands = list(sample.get("candidates") or ["A", "B", "C", "D"])
                n_cands = len(cands)
                prompt = str(sample.get("prompt") or sample.get("question") or "")
                if recipe_config.layout_mode == "flex_twice":
                    prompt = f"{prompt}\n[Re-read Context]\n{prompt}"
                category = str(sample.get("category") or sample.get("slice_key") or "general")

                cand_feats = [hash_decision_features(prompt, str(c), category, feature_dim=fdim) for c in cands]
                logits = [
                    sum(w_vec[idx] * val for idx, val in cand_feats[c_i])
                    + (bias_vec[c_i] if c_i < len(bias_vec) else 0.0)
                    for c_i in range(n_cands)
                ]
                probs = softmax_probs(logits)
                target_q = _target_distribution(sample, n_cands)

                if recipe_config.method == "jev_ce_sft":
                    step_loss += _kl_divergence(target_q, probs)
                    for c_i in range(n_cands):
                        diff = probs[c_i] - target_q[c_i]
                        for idx, val in cand_feats[c_i]:
                            grad_w[idx] += diff * val
                        if c_i < len(grad_b):
                            grad_b[c_i] += diff
                else:
                    # jev_candidate_rl: candidate group relative advantage + SFT replay + reference KL
                    gold_idx = max(range(n_cands), key=target_q.__getitem__)
                    raw_cand_rewards = sample.get("candidate_rewards")
                    has_custom_rewards = (
                        isinstance(raw_cand_rewards, (list, tuple)) and len(raw_cand_rewards) == n_cands
                    )
                    if has_custom_rewards:
                        rewards = [float(r) for r in raw_cand_rewards]
                        mean_r = sum(p * r for p, r in zip(probs, rewards, strict=False))
                        # Preserve true continuous reward margins without per-sample std cancellation.
                        advantages = [max(-2.0, min(2.0, r - mean_r)) for r in rewards]
                    else:
                        rewards = [1.0 if i == gold_idx else 0.0 for i in range(n_cands)]
                        mean_r = sum(p * r for p, r in zip(probs, rewards, strict=False))
                        var_r = sum(p * ((r - mean_r) ** 2) for p, r in zip(probs, rewards, strict=False))
                        std_r = math.sqrt(var_r + 1e-6)
                        advantages = [(r - mean_r) / std_r for r in rewards]

                    ref_logits = [sum(ref_w[idx] * val for idx, val in cand_feats[c_i]) for c_i in range(n_cands)]
                    ref_probs = softmax_probs(ref_logits)
                    kl_ref = _kl_divergence(probs, ref_probs)
                    sft_loss = _kl_divergence(target_q, probs)
                    step_loss += (
                        (1.0 - mean_r)
                        + recipe_config.rl_sft_replay_coef * sft_loss
                        + recipe_config.rl_kl_ref_coef * kl_ref
                    )
                    expected_adv = sum(probs[i] * advantages[i] for i in range(n_cands))
                    for c_i in range(n_cands):
                        pg_grad = -probs[c_i] * (advantages[c_i] - expected_adv)
                        replay_grad = recipe_config.rl_sft_replay_coef * (probs[c_i] - target_q[c_i])
                        kl_grad = recipe_config.rl_kl_ref_coef * (probs[c_i] - ref_probs[c_i])
                        total_c_grad = pg_grad + replay_grad + kl_grad
                        for idx, val in cand_feats[c_i]:
                            grad_w[idx] += total_c_grad * val
                        if c_i < len(grad_b):
                            grad_b[c_i] += total_c_grad

            inv_b = 1.0 / len(batch)
            cosine_scale = 0.5 * (1.0 + math.cos(math.pi * (step - 1) / max(1, total_steps)))
            step_lr = eff_lr * max(0.1, cosine_scale)
            for i in range(fdim):
                w_vec[i] -= step_lr * (grad_w[i] * inv_b + weight_decay * (w_vec[i] - ref_w[i]))
            for i, bias in enumerate(bias_vec):
                bias_vec[i] = bias - step_lr * (grad_b[i] * inv_b)

            cur_weights["w"] = [round(v, 8) for v in w_vec]
            cur_weights["option_bias"] = [round(v, 8) for v in bias_vec]
            last_loss = step_loss * inv_b
            executed_steps += 1

            if early_stop_records:
                _, mon_acc = self._evaluate_monitor_loss(cur_weights, early_stop_records, recipe_config.layout_mode)
                if mon_acc >= best_monitor_acc:
                    best_monitor_acc = mon_acc
                    best_weights_snapshot = json.loads(json.dumps(cur_weights))

            if step % recipe_config.save_every_steps == 0 or step == total_steps:
                journal.save_step(
                    step,
                    dict(
                        step=step,
                        weights=cur_weights,
                        last_loss=last_loss,
                    ),
                )
            crash_marker = journal.root / "simulated_crash_fired.flag"
            if crash_step is not None and int(crash_step) == step and not crash_marker.exists():
                crash_marker.parent.mkdir(parents=True, exist_ok=True)
                crash_marker.write_text(str(step), encoding="utf-8")
                raise RecoverableExecutionError(f"Interrupted JEV training at step {step}")

        final_weights = best_weights_snapshot if best_weights_snapshot is not None else cur_weights
        blob_sha, blob_bytes = self._publish_portable_weights(final_weights)
        journal.mark_completed(total_steps, blob_sha)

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
            train_loss=float(last_loss),
            early_stop_metric=best_monitor_acc if early_stop_records else None,
            compute_usage=TrainingComputeUsage(
                gpu_seconds=0.0,
                train_steps=executed_steps,
                peak_vram_mb=0.0,
                device_count=0,
            ),
            decontamination=decontamination_receipt,
            metrics=dict(
                train_loss=float(last_loss),
                executed_steps=float(executed_steps),
                resumed_from_step=float(resumed_from_step),
            ),
        )

    def _train_hf_qwen35(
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
        dataset_sha256: str,
        decontamination_receipt: DecontaminationReceipt | None,
        slice_scores_hint: dict[str, float] | None,
    ) -> TrainResult:
        """PyTorch + HuggingFace Qwen3.5 System-1 single-token candidate probability trainer."""
        try:
            import torch
            import torch.nn.functional as F
            from transformers import AutoTokenizer

            from corsi.adapters.target.jev_model.piccolo_protocol import (
                FlexLayout,
                attach_bidirectional_full_attention_hooks,
                compile_decision_prompt_ids,
                forward_candidate_logits,
                load_hf_decision_model,
            )
        except ImportError as exc:
            raise RuntimeError(
                "engine='hf_qwen35_jev' requires PyTorch and transformers installed on a GPU host"
            ) from exc

        t0 = time.monotonic()
        device = torch.device(f"cuda:{self.devices[0]}" if torch.cuda.is_available() and self.devices else "cpu")
        dtype = (
            torch.bfloat16
            if self.precision == "bf16" and device.type == "cuda"
            else (torch.float16 if self.precision == "fp16" and device.type == "cuda" else torch.float32)
        )
        peft_dir: str | None = None
        if parent_ref.blob_sha256 and parent_ref.format == "hf_full_safetensors":
            model_source = str(self.blob_store.resolve(parent_ref.blob_sha256))
        elif parent_ref.blob_sha256 and parent_ref.format == "peft_lora":
            model_source = parent_ref.base_model
            peft_dir = str(self.blob_store.resolve(parent_ref.blob_sha256))
        else:
            model_source = parent_ref.base_model

        tok_source = peft_dir if peft_dir and (Path(peft_dir) / "tokenizer_config.json").is_file() else model_source
        tokenizer = AutoTokenizer.from_pretrained(tok_source, trust_remote_code=True)
        try:
            flex_layout: FlexLayout | None = FlexLayout(tokenizer)
        except Exception:
            flex_layout = None

        use_lora = recipe_config.finetune_type == "lora" or peft_dir is not None
        model, decoder, head = load_hf_decision_model(
            source=model_source,
            torch_dtype=dtype,
            device=device,
            peft_adapter_dir=peft_dir,
            is_trainable=True,
            lora_rank=recipe_config.lora_rank,
            lora_alpha=recipe_config.lora_alpha,
            apply_lora=(recipe_config.finetune_type == "lora" and peft_dir is None),
        )
        out_format: str = "peft_lora" if use_lora else "hf_full_safetensors"

        if not use_lora:
            base_obj = model.get_base_model() if hasattr(model, "get_base_model") else model
            visual = getattr(base_obj, "visual", None) or getattr(getattr(base_obj, "model", None), "visual", None)
            if visual is not None:
                for param in visual.parameters():
                    param.requires_grad_(False)

        hooks: list[object] = []
        if recipe_config.bidirectional_full_attn:
            hooks = attach_bidirectional_full_attention_hooks(model, decoder)

        def _compile_sample(sample: dict):
            return compile_decision_prompt_ids(
                tokenizer,
                flex_layout,
                sample,
                layout_mode=recipe_config.layout_mode,
                max_seq_len=recipe_config.max_seq_len,
                twice_max_tokens=3000,
                allow_truncation=True,
            )

        compiled_train = [_compile_sample(sample) for sample in train_records]
        compiled_monitor = [_compile_sample(sample) for sample in early_stop_records]

        ref_probs_cache: dict[int, list[float]] = {}
        if (
            recipe_config.method == "jev_candidate_rl"
            and recipe_config.rl_kl_ref_coef > 0.0
            and not hasattr(model, "disable_adapter")
        ):
            model.eval()
            with torch.inference_mode():
                for idx, comp in enumerate(compiled_train):
                    ids_t = torch.tensor([comp.input_ids], dtype=torch.long, device=device)
                    r_logits = forward_candidate_logits(
                        model=model,
                        decoder=decoder,
                        head=head,
                        input_ids=ids_t,
                        candidate_token_ids=comp.candidate_token_ids,
                    )
                    ref_probs_cache[idx] = F.softmax(r_logits, dim=-1).cpu().tolist()

        trainable_params = [p for p in model.parameters() if p.requires_grad]
        optimizer = torch.optim.AdamW(
            trainable_params,
            lr=recipe_config.learning_rate,
            weight_decay=float(recipe_config.extra_knobs.get("weight_decay", 0.01)),
        )
        if device.type == "cuda":
            torch.cuda.reset_peak_memory_stats(device)

        batch_size = max(1, min(len(train_records), recipe_config.global_batch_size))
        total_steps = int(
            recipe_config.max_steps or max(1, math.ceil(len(train_records) / batch_size * recipe_config.num_epochs))
        )
        warmup_steps = max(0, int(round(total_steps * recipe_config.warmup_ratio)))
        executed_steps = 0
        last_loss = 0.0
        best_monitor_acc = -1.0
        best_state_cpu: dict[str, object] | None = None

        try:
            for step in range(resumed_from_step + 1, total_steps + 1):
                if warmup_steps > 0 and step <= warmup_steps:
                    lr_scale = float(step) / float(warmup_steps)
                elif recipe_config.lr_scheduler == "cosine":
                    progress = float(step - warmup_steps) / float(max(1, total_steps - warmup_steps))
                    lr_scale = max(0.1, 0.5 * (1.0 + math.cos(math.pi * min(1.0, progress))))
                else:
                    lr_scale = 1.0
                for group in optimizer.param_groups:
                    group["lr"] = recipe_config.learning_rate * lr_scale

                model.train()
                optimizer.zero_grad()
                start_idx = ((step - 1) * batch_size) % len(train_records)
                batch_indices = [(start_idx + offset) % len(train_records) for offset in range(batch_size)]
                step_loss_val = 0.0
                inv_batch = 1.0 / len(batch_indices)

                for sample_idx in batch_indices:
                    sample = train_records[sample_idx]
                    comp = compiled_train[sample_idx]
                    ids_t = torch.tensor([comp.input_ids], dtype=torch.long, device=device)
                    cand_logits = forward_candidate_logits(
                        model=model,
                        decoder=decoder,
                        head=head,
                        input_ids=ids_t,
                        candidate_token_ids=comp.candidate_token_ids,
                    )
                    log_probs = F.log_softmax(cand_logits, dim=-1)
                    target_q = torch.tensor(
                        _target_distribution(sample, len(comp.candidate_token_ids)),
                        dtype=torch.float32,
                        device=device,
                    )

                    if recipe_config.method == "jev_ce_sft":
                        sample_loss = -(target_q * log_probs).sum()
                    else:
                        probs = F.softmax(cand_logits, dim=-1)
                        n_cands = len(comp.candidate_token_ids)
                        raw_cand_rewards = sample.get("candidate_rewards")
                        if isinstance(raw_cand_rewards, (list, tuple)) and len(raw_cand_rewards) == n_cands:
                            rewards = torch.tensor(
                                [float(r) for r in raw_cand_rewards],
                                dtype=torch.float32,
                                device=device,
                            )
                            mean_r = (probs.detach() * rewards).sum()
                            # Preserve continuous cost-aware reward margins across candidates.
                            advantages = torch.clamp(rewards - mean_r, min=-2.0, max=2.0)
                        else:
                            gold_idx = int(torch.argmax(target_q).item())
                            rewards = torch.zeros_like(probs)
                            rewards[gold_idx] = 1.0
                            mean_r = (probs.detach() * rewards).sum()
                            var_r = (probs.detach() * ((rewards - mean_r) ** 2)).sum()
                            std_r = torch.sqrt(var_r + 1e-6)
                            advantages = (rewards - mean_r) / std_r
                        pg_loss = -(probs.detach() * advantages * log_probs).sum()
                        sft_loss = -(target_q * log_probs).sum()
                        if recipe_config.rl_kl_ref_coef > 0.0:
                            if hasattr(model, "disable_adapter"):
                                with model.disable_adapter(), torch.inference_mode():
                                    ref_logits = forward_candidate_logits(
                                        model=model,
                                        decoder=decoder,
                                        head=head,
                                        input_ids=ids_t,
                                        candidate_token_ids=comp.candidate_token_ids,
                                    )
                                    ref_probs = F.softmax(ref_logits, dim=-1)
                            else:
                                ref_probs = torch.tensor(
                                    ref_probs_cache.get(sample_idx),
                                    dtype=torch.float32,
                                    device=device,
                                )
                            kl_ref = (probs * (log_probs - torch.log(ref_probs.clamp_min(1e-8)))).sum()
                        else:
                            kl_ref = torch.tensor(0.0, device=device)
                        sample_loss = (
                            pg_loss
                            + recipe_config.rl_sft_replay_coef * sft_loss
                            + recipe_config.rl_kl_ref_coef * kl_ref
                        )

                    scaled_loss = sample_loss * inv_batch
                    scaled_loss.backward()
                    step_loss_val += float(scaled_loss.detach().cpu().item())

                torch.nn.utils.clip_grad_norm_(trainable_params, 1.0)
                optimizer.step()
                last_loss = step_loss_val
                executed_steps += 1

                if compiled_monitor and (step % recipe_config.save_every_steps == 0 or step == total_steps):
                    model.eval()
                    correct = 0
                    with torch.inference_mode():
                        for m_sample, m_comp in zip(early_stop_records, compiled_monitor, strict=False):
                            m_ids = torch.tensor([m_comp.input_ids], dtype=torch.long, device=device)
                            m_logits = forward_candidate_logits(
                                model=model,
                                decoder=decoder,
                                head=head,
                                input_ids=m_ids,
                                candidate_token_ids=m_comp.candidate_token_ids,
                            )
                            pred_idx = int(torch.argmax(m_logits).item())
                            target_q = _target_distribution(m_sample, len(m_comp.candidate_token_ids))
                            gold_idx = max(range(len(target_q)), key=target_q.__getitem__)
                            if pred_idx == gold_idx:
                                correct += 1
                    mon_acc = float(correct) / float(len(compiled_monitor))
                    if mon_acc >= best_monitor_acc:
                        best_monitor_acc = mon_acc
                        if use_lora:
                            best_state_cpu = {
                                k: v.detach().cpu().clone() for k, v in model.state_dict().items() if "lora_" in k
                            }

                if step % recipe_config.save_every_steps == 0 or step == total_steps:
                    journal.save_step(step, dict(step=step, last_loss=last_loss))

            if best_state_cpu is not None:
                model.load_state_dict(best_state_cpu, strict=False)

            temp_dir = Path(tempfile.mkdtemp(prefix="qwen35-jev-", dir=str(self.blob_store.staging_dir)))
            try:
                model.save_pretrained(temp_dir, safe_serialization=True)
                tokenizer.save_pretrained(temp_dir)
                blob_sha, blob_bytes = self.blob_store.put_directory(temp_dir)
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)
        finally:
            for h in hooks:
                try:
                    h.remove()
                except Exception:
                    logging.getLogger(__name__).debug("Could not remove a training hook", exc_info=True)
            del optimizer, model, decoder, head
            gc.collect()
            if device.type == "cuda":
                torch.cuda.empty_cache()

        journal.mark_completed(total_steps, blob_sha)
        elapsed_s = max(0.001, time.monotonic() - t0)
        peak_vram = float(torch.cuda.max_memory_allocated(device)) / (1024.0 * 1024.0) if device.type == "cuda" else 0.0
        out_ref = ModelRef(
            model_id=output_model_id,
            base_model=parent_ref.base_model,
            base_revision=parent_ref.base_revision,
            format=out_format,  # type: ignore[arg-type]
            blob_sha256=blob_sha,
            blob_size_bytes=blob_bytes,
            inference_protocol="jev_systemone",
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
            train_loss=last_loss,
            early_stop_metric=best_monitor_acc if compiled_monitor else None,
            compute_usage=TrainingComputeUsage(
                gpu_seconds=elapsed_s * max(1, len(self.devices)),
                train_steps=executed_steps,
                peak_vram_mb=peak_vram,
                device_count=len(self.devices),
            ),
            decontamination=decontamination_receipt,
            metrics=dict(train_loss=last_loss, executed_steps=float(executed_steps)),
        )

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
        if self.engine == "hf_qwen35_jev":
            return self._train_hf_qwen35(
                parent_ref=parent_ref,
                train_records=train_records,
                early_stop_records=early_stop_records,
                recipe_config=recipe_config,
                output_model_id=output_model_id,
                job_fingerprint=job_fingerprint,
                journal=journal,
                resumed_from_step=resumed_from_step,
                dataset_sha256=dataset_sha256,
                decontamination_receipt=decontamination_receipt,
                slice_scores_hint=slice_scores_hint,
            )
        return self._train_portable(
            parent_ref=parent_ref,
            train_records=train_records,
            early_stop_records=early_stop_records,
            recipe_config=recipe_config,
            output_model_id=output_model_id,
            job_fingerprint=job_fingerprint,
            journal=journal,
            resumed_from_step=resumed_from_step,
            resume_payload=resume_payload,
            dataset_sha256=dataset_sha256,
            decontamination_receipt=decontamination_receipt,
            slice_scores_hint=slice_scores_hint,
        )

    def _resolve_safetensors_dir(self, ref_or_id: ModelRef | str) -> Path:
        if isinstance(ref_or_id, ModelRef):
            if ref_or_id.blob_sha256:
                return self.blob_store.resolve(ref_or_id.blob_sha256)
            candidate = Path(ref_or_id.base_model)
            if candidate.is_dir():
                return candidate
            raise FileNotFoundError(
                f"ModelRef {ref_or_id.model_id!r} has no blob_sha256 and base_model is not a local dir"
            )
        return self.blob_store.resolve(ref_or_id)

    def _merge_safetensors(
        self,
        *,
        parent_refs: tuple[ModelRef, ...],
        recipe_config: TrainRecipeConfig,
        output_model_id: str,
        job_fingerprint: str,
        slice_scores_hint: dict[str, float] | None,
    ) -> TrainResult:
        """Streaming tensor-by-tensor linear or TIES merge over `.safetensors` checkpoints."""
        import torch
        from safetensors import safe_open
        from safetensors.torch import save_file

        by_id = {ref.model_id: ref for ref in parent_refs}
        by_sha = {ref.blob_sha256: ref for ref in parent_refs if ref.blob_sha256}

        base_ref = parent_refs[0]
        source_refs = [by_id.get(src_id) or by_sha.get(src_id) for src_id, _ in recipe_config.merge_sources]
        peft_sources = [r for r in source_refs if r is not None and r.format == "peft_lora"]
        zero_base_lora = bool(peft_sources) and base_ref.format != "peft_lora"
        template_ref = peft_sources[0] if zero_base_lora else base_ref
        out_format = template_ref.format

        base_dir = self._resolve_safetensors_dir(template_ref)
        base_shards = sorted(base_dir.glob("*.safetensors"))
        if not base_shards:
            raise FileNotFoundError(f"No .safetensors files found in base checkpoint {base_dir}")

        source_entries: list[tuple[Path, float, dict[str, Path]]] = []
        for src_id, alpha in recipe_config.merge_sources:
            ref = by_id.get(src_id) or by_sha.get(src_id)
            src_dir = self._resolve_safetensors_dir(ref if ref is not None else src_id)
            shard_map: dict[str, Path] = {}
            for shard in sorted(src_dir.glob("*.safetensors")):
                with safe_open(str(shard), framework="pt", device="cpu") as f:
                    for key in f.keys():
                        shard_map[key] = shard
            source_entries.append((src_dir, float(alpha), shard_map))

        temp_dir = Path(tempfile.mkdtemp(prefix="qwen35-merge-", dir=str(self.blob_store.staging_dir)))
        try:
            for item in base_dir.iterdir():
                if item.is_file() and item.suffix != ".safetensors":
                    shutil.copy2(item, temp_dir / item.name)

            density = float(recipe_config.ties_density)
            merged_tensors_count = 0
            for base_shard in base_shards:
                out_tensors: dict[str, torch.Tensor] = {}
                with safe_open(str(base_shard), framework="pt", device="cpu") as f_base:
                    keys = list(f_base.keys())
                    for key in keys:
                        base_raw = f_base.get_tensor(key)
                        orig_dtype = base_raw.dtype
                        base_f = torch.zeros_like(base_raw, dtype=torch.float32) if zero_base_lora else base_raw.float()

                        if recipe_config.method == "linear_merge":
                            acc = base_f.clone()
                            for _, alpha, shard_map in source_entries:
                                src_shard = shard_map.get(key)
                                if src_shard is None:
                                    raise ValueError(f"Missing tensor {key!r} in linear_merge source")
                                with safe_open(str(src_shard), framework="pt", device="cpu") as f_s:
                                    src_f = f_s.get_tensor(key).float()
                                if src_f.shape != base_f.shape:
                                    raise ValueError(f"Shape mismatch merging {key!r}: {src_f.shape} vs {base_f.shape}")
                                acc.add_(src_f - base_f, alpha=alpha)
                            out_tensors[key] = acc.to(dtype=orig_dtype)
                        else:
                            trimmed_deltas: list[tuple[torch.Tensor, float]] = []
                            for _, alpha, shard_map in source_entries:
                                src_shard = shard_map.get(key)
                                if src_shard is None:
                                    raise ValueError(f"Missing tensor {key!r} in ties_merge source")
                                with safe_open(str(src_shard), framework="pt", device="cpu") as f_s:
                                    src_f = f_s.get_tensor(key).float()
                                if src_f.shape != base_f.shape:
                                    raise ValueError(
                                        f"Shape mismatch TIES-merging {key!r}: {src_f.shape} vs {base_f.shape}"
                                    )
                                delta = src_f - base_f
                                numel = delta.numel()
                                keep_k = max(1, int(math.ceil(numel * density)))
                                if 0 < keep_k < numel:
                                    flat_abs = delta.reshape(-1).abs()
                                    thresh = torch.topk(flat_abs, keep_k, largest=True, sorted=False).values.min()
                                    delta = torch.where(
                                        (delta.abs() >= thresh) & (delta != 0),
                                        delta,
                                        torch.zeros_like(delta),
                                    )
                                trimmed_deltas.append((delta, alpha))

                            mass = torch.zeros_like(base_f)
                            for delta, alpha in trimmed_deltas:
                                mass.add_(delta, alpha=alpha)
                            elected_sign = torch.sign(mass)

                            agree_sum = torch.zeros_like(base_f)
                            agree_weight = torch.zeros_like(base_f)
                            for delta, alpha in trimmed_deltas:
                                directed = delta * alpha
                                mask = (directed * elected_sign) > 0
                                agree_sum = torch.where(mask, agree_sum + directed, agree_sum)
                                agree_weight = torch.where(mask, agree_weight + abs(alpha), agree_weight)
                            merged_delta = torch.where(
                                agree_weight > 0,
                                agree_sum / agree_weight.clamp_min(1e-12),
                                torch.zeros_like(base_f),
                            )
                            out_tensors[key] = (base_f + merged_delta).to(dtype=orig_dtype)
                        merged_tensors_count += 1

                save_file(out_tensors, str(temp_dir / base_shard.name))

            blob_sha, blob_bytes = self.blob_store.put_directory(temp_dir)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        out_ref = ModelRef(
            model_id=output_model_id,
            base_model=base_ref.base_model,
            base_revision=base_ref.base_revision,
            format=out_format,
            blob_sha256=blob_sha,
            blob_size_bytes=blob_bytes,
            inference_protocol=base_ref.inference_protocol,
            inference_config_path=base_ref.inference_config_path,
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
            compute_usage=TrainingComputeUsage(
                gpu_seconds=0.0,
                train_steps=0,
                peak_vram_mb=0.0,
                device_count=0,
            ),
            decontamination=None,
            metrics=dict(
                merged_parent_count=float(len(parent_refs)),
                merged_tensors=float(merged_tensors_count),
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
        if parent_refs[0].format in ("hf_full_safetensors", "peft_lora") or (
            self.engine == "hf_qwen35_jev" and parent_refs[0].format != "portable_json_weights"
        ):
            return self._merge_safetensors(
                parent_refs=parent_refs,
                recipe_config=recipe_config,
                output_model_id=output_model_id,
                job_fingerprint=job_fingerprint,
                slice_scores_hint=slice_scores_hint,
            )

        fdim = int(recipe_config.extra_knobs.get("feature_dim", self.feature_dim))
        by_id = {ref.model_id: ref for ref in parent_refs}
        by_sha = {ref.blob_sha256: ref for ref in parent_refs if ref.blob_sha256}

        base_loaded = self._load_portable_weights(parent_refs[0], fdim)
        base_numeric = {"w": base_loaded["w"], "option_bias": base_loaded["option_bias"]}
        sources: list[tuple[dict[str, object], float]] = []
        for src_id, alpha in recipe_config.merge_sources:
            ref = by_id.get(src_id) or by_sha.get(src_id)
            if ref is not None:
                loaded = self._load_portable_weights(ref, fdim)
            else:
                slot = self.blob_store.resolve(src_id)
                loaded = json.loads((slot / "weights.json").read_text(encoding="utf-8"))
            sources.append(({"w": loaded["w"], "option_bias": loaded["option_bias"]}, alpha))

        if recipe_config.method == "linear_merge":
            merged_numeric = linear_merge_tensors(base_numeric, sources)
        else:
            merged_numeric = ties_merge_tensors(base_numeric, sources, density=recipe_config.ties_density)

        out_payload = dict(
            schema_version=1,
            engine="portable_jev",
            feature_dim=fdim,
            w=[round(float(x), 8) for x in merged_numeric["w"]],  # type: ignore[index]
            option_bias=[round(float(x), 8) for x in merged_numeric["option_bias"]],  # type: ignore[index]
        )
        blob_sha, blob_bytes = self._publish_portable_weights(out_payload)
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
