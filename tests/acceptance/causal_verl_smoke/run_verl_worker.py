"""Real `verl` Agentic GRPO LoRA worker invoked by `VerlAgentRLTrainerAdapter`.

Uses `verl.protocol.DataProto` and `verl.trainer.ppo.core_algos.compute_policy_loss`
to execute prefix-faithful autoregressive LM RL updates on GPU.
"""

from __future__ import annotations

import json
import math
import os
import sys
from pathlib import Path
from typing import Any

import numpy as np
import torch
import torch.nn.functional as F

from corsi.adapters.target.jev_model.piccolo_protocol import load_hf_decision_model
from corsi.substrate.storage.blob_store import BlobStore


def _pad_and_pack_rollouts(
    records: list[dict[str, Any]],
    *,
    pad_token_id: int,
    max_seq_len: int = 2048,
) -> tuple[dict[str, torch.Tensor], np.ndarray, int]:
    prompt_seqs: list[list[int]] = []
    comp_seqs: list[list[int]] = []
    old_lp_seqs: list[list[float]] = []
    rewards: list[float] = []
    advantages: list[float] = []
    rollout_weights: list[float] = []
    group_ids: list[str] = []

    for row in records:
        p_ids = [int(t) for t in row["prompt_token_ids"]]
        c_ids = [int(t) for t in row["completion_token_ids"]]
        if len(p_ids) + len(c_ids) > max_seq_len:
            keep_p = max(16, max_seq_len - len(c_ids))
            p_ids = p_ids[-keep_p:]
            c_ids = c_ids[: max(1, max_seq_len - len(p_ids))]
        raw_lp = row.get("completion_logprobs")
        if isinstance(raw_lp, list) and len(raw_lp) >= len(c_ids):
            c_lp = [float(raw_lp[i]) for i in range(len(c_ids))]
        else:
            c_lp = [-1.0] * len(c_ids)
        prompt_seqs.append(p_ids)
        comp_seqs.append(c_ids)
        old_lp_seqs.append(c_lp)
        rewards.append(float(row.get("reward", 0.0)))
        advantages.append(float(row.get("advantage", 0.0)))
        rollout_weights.append(float(row.get("per_token_loss_weight", 1.0 / max(1, len(c_ids)))))
        group_ids.append(str(row.get("group_id", "g0")))

    bsz = len(records)
    max_prompt = max(len(p) for p in prompt_seqs)
    max_resp = max(len(c) for c in comp_seqs)
    total_len = max_prompt + max_resp

    input_ids = torch.full((bsz, total_len), pad_token_id, dtype=torch.long)
    attention_mask = torch.zeros((bsz, total_len), dtype=torch.long)
    responses = torch.full((bsz, max_resp), pad_token_id, dtype=torch.long)
    response_mask = torch.zeros((bsz, max_resp), dtype=torch.float32)
    old_log_probs = torch.zeros((bsz, max_resp), dtype=torch.float32)
    adv_tensor = torch.zeros((bsz, max_resp), dtype=torch.float32)
    reward_tensor = torch.zeros((bsz, max_resp), dtype=torch.float32)
    weight_tensor = torch.zeros((bsz, max_resp), dtype=torch.float32)

    for i in range(bsz):
        p = prompt_seqs[i]
        c = comp_seqs[i]
        lp = old_lp_seqs[i]
        p_start = max_prompt - len(p)
        input_ids[i, p_start:max_prompt] = torch.tensor(p, dtype=torch.long)
        attention_mask[i, p_start:max_prompt] = 1
        input_ids[i, max_prompt : max_prompt + len(c)] = torch.tensor(c, dtype=torch.long)
        attention_mask[i, max_prompt : max_prompt + len(c)] = 1
        responses[i, : len(c)] = torch.tensor(c, dtype=torch.long)
        response_mask[i, : len(c)] = 1.0
        old_log_probs[i, : len(c)] = torch.tensor(lp, dtype=torch.float32)
        adv_tensor[i, : len(c)] = advantages[i]
        weight_tensor[i, : len(c)] = rollout_weights[i]
        reward_tensor[i, len(c) - 1] = rewards[i]

    return (
        dict(
            input_ids=input_ids,
            attention_mask=attention_mask,
            responses=responses,
            response_mask=response_mask,
            old_log_probs=old_log_probs,
            advantages=adv_tensor,
            token_level_rewards=reward_tensor,
            rollout_weights=weight_tensor,
        ),
        np.array(group_ids, dtype=object),
        max_prompt,
    )


def _gather_unpadded_token_logprobs(
    model: Any,
    mb_ids: torch.Tensor,
    mb_mask: torch.Tensor,
    mb_resp: torch.Tensor,
    mb_rmask: torch.Tensor,
    *,
    max_prompt: int,
) -> torch.Tensor:
    """Compute exact per-token logprobs without left/right padding drift (micro-batch=1)."""
    assert mb_ids.shape[0] == 1
    p_len = int(mb_mask[0, :max_prompt].sum().item())
    c_len = int(mb_rmask[0].sum().item())
    p_slice = mb_ids[:, max_prompt - p_len : max_prompt]
    c_slice = mb_resp[:, :c_len]
    seq_ids = torch.cat([p_slice, c_slice], dim=1)
    seq_mask = torch.ones_like(seq_ids)

    out = model(input_ids=seq_ids, attention_mask=seq_mask, use_cache=False)
    logits = out.logits
    resp_logits = logits[:, p_len - 1 : p_len - 1 + c_len, :].float()
    log_probs = F.log_softmax(resp_logits, dim=-1)
    gathered = torch.gather(log_probs, dim=-1, index=c_slice.unsqueeze(-1)).squeeze(-1)

    full_gathered = torch.zeros_like(mb_rmask, dtype=torch.float32)
    full_gathered[:, :c_len] = gathered
    return full_gathered


def run_verl_job(manifest_path: Path) -> dict[str, Any]:
    job = json.loads(manifest_path.read_text(encoding="utf-8"))
    rollouts_path = Path(job["rollouts_path"])
    output_dir = Path(job["output_dir"])
    output_dir.mkdir(parents=True, exist_ok=True)
    recipe = dict(job.get("recipe") or {})
    records = [
        json.loads(line)
        for line in rollouts_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not records:
        raise ValueError("verl worker received empty prefix_faithful_rollouts.jsonl")

    import verl
    from verl.protocol import DataProto
    from verl.trainer.ppo.core_algos import compute_policy_loss, kl_penalty

    if os.environ.get("CORSI_VERL_WORKER_MODE") == "mock":
        tensors, group_idx, _ = _pad_and_pack_rollouts(records, pad_token_id=0)
        dp = DataProto.from_single_dict(
            tensors,
            meta_info=dict(
                verl_version=getattr(verl, "__version__", "unknown"),
                group_index=group_idx.tolist(),
            ),
        )
        b = dp.batch
        dummy_cur = b["old_log_probs"].clone().requires_grad_(True)
        loss, clipfrac, kl, _ = compute_policy_loss(
            old_log_prob=b["old_log_probs"],
            log_prob=dummy_cur,
            advantages=b["advantages"],
            response_mask=b["response_mask"],
            cliprange=0.2,
            loss_agg_mode="token-mean",
        )
        loss.backward()
        (output_dir / "adapter_config.json").write_text(
            json.dumps({"peft_type": "LORA", "r": int(recipe.get("lora_rank", 16))}),
            encoding="utf-8",
        )
        (output_dir / "adapter_model.safetensors").write_bytes(b"mock-verl-lora-bytes")
        metrics = dict(
            completed_steps=max(1, int(recipe.get("max_steps", 2))),
            train_loss=float(loss.detach().item()),
            pg_clipfrac=float(clipfrac.detach().item()),
            ppo_kl=float(kl.detach().item()),
            peak_vram_mb=0.0,
            used_verl_dataproto=1.0,
        )
        (output_dir / "train_metrics.json").write_text(
            json.dumps(metrics, indent=2, sort_keys=True), encoding="utf-8"
        )
        return metrics

    from transformers import AutoTokenizer

    base_model = str(job["base_model"])
    parent_sha = job.get("parent_blob_sha256")
    blob_store_dir = job.get("blob_store_dir")
    peft_dir: str | None = None
    if parent_sha and blob_store_dir:
        peft_dir = str(BlobStore(blob_store_dir).resolve(parent_sha))

    tokenizer = AutoTokenizer.from_pretrained(base_model, trust_remote_code=True)
    pad_id = int(
        tokenizer.pad_token_id
        if tokenizer.pad_token_id is not None
        else (tokenizer.eos_token_id or 0)
    )
    tensors, group_idx, max_prompt = _pad_and_pack_rollouts(records, pad_token_id=pad_id)

    data_proto = DataProto.from_single_dict(
        tensors,
        meta_info=dict(
            verl_version=getattr(verl, "__version__", "unknown"),
            group_index=group_idx.tolist(),
        ),
    )

    device = torch.device("cuda:0" if torch.cuda.is_available() else "cpu")
    dtype = torch.bfloat16 if device.type == "cuda" else torch.float32
    lora_rank = int(recipe.get("lora_rank", 16))
    lora_alpha = int(recipe.get("lora_alpha", 32))
    lr = float(recipe.get("learning_rate", 5e-6))
    max_steps = max(1, int(recipe.get("max_steps", 3)))
    kl_coef = float(recipe.get("rl_kl_ref_coef", recipe.get("kl_coef", 0.02)))
    tis_clip_max = float((recipe.get("extra_knobs") or {}).get("tis_clip_max", 5.0))

    model, _, _ = load_hf_decision_model(
        source=base_model,
        torch_dtype=dtype,
        device=device,
        peft_adapter_dir=peft_dir,
        is_trainable=True,
        lora_rank=lora_rank,
        lora_alpha=lora_alpha,
        apply_lora=(peft_dir is None),
    )
    if hasattr(model, "enable_input_require_grads"):
        try:
            model.enable_input_require_grads()
        except Exception:
            pass
    if hasattr(model, "gradient_checkpointing_enable"):
        try:
            model.gradient_checkpointing_enable()
        except Exception:
            pass
    model.train()

    optimizer = torch.optim.AdamW(
        [p for p in model.parameters() if p.requires_grad],
        lr=lr,
        weight_decay=0.0,
    )

    if device.type == "cuda":
        torch.cuda.reset_peak_memory_stats(device)

    batch = data_proto.batch
    n_total = batch["input_ids"].shape[0]
    losses: list[float] = []
    clipfracs: list[float] = []
    kls: list[float] = []
    grad_norms: list[float] = []

    for _step in range(max_steps):
        optimizer.zero_grad(set_to_none=True)
        step_loss_val = 0.0
        for idx in range(n_total):
            mb_ids = batch["input_ids"][idx : idx + 1].to(device)
            mb_mask = batch["attention_mask"][idx : idx + 1].to(device)
            mb_resp = batch["responses"][idx : idx + 1].to(device)
            mb_rmask = batch["response_mask"][idx : idx + 1].to(device)
            mb_old_lp = batch["old_log_probs"][idx : idx + 1].to(device)
            mb_adv = batch["advantages"][idx : idx + 1].to(device)
            mb_rw = batch["rollout_weights"][idx : idx + 1].to(device)

            cur_lp = _gather_unpadded_token_logprobs(
                model,
                mb_ids,
                mb_mask,
                mb_resp,
                mb_rmask,
                max_prompt=max_prompt,
            )
            norm_w = mb_rw * mb_rmask.sum(dim=-1, keepdim=True).clamp(min=1.0)
            norm_w = torch.clamp(norm_w, max=tis_clip_max)
            weighted_adv = mb_adv * norm_w

            pg_loss, pg_clipfrac, ppo_kl, _ = compute_policy_loss(
                old_log_prob=mb_old_lp,
                log_prob=cur_lp,
                advantages=weighted_adv,
                response_mask=mb_rmask,
                cliprange=0.2,
                loss_agg_mode="token-mean",
            )

            total_loss = pg_loss
            if kl_coef > 0.0 and hasattr(model, "disable_adapter"):
                with torch.no_grad():
                    with model.disable_adapter():
                        ref_lp = _gather_unpadded_token_logprobs(
                            model,
                            mb_ids,
                            mb_mask,
                            mb_resp,
                            mb_rmask,
                            max_prompt=max_prompt,
                        )
                kl_mat = kl_penalty(cur_lp, ref_lp, kl_penalty="low_var_kl")
                kl_loss = (kl_mat * mb_rmask).sum() / mb_rmask.sum().clamp(min=1.0)
                total_loss = total_loss + kl_coef * kl_loss

            scaled = total_loss / float(n_total)
            scaled.backward()
            step_loss_val += float(total_loss.detach().item()) / float(n_total)
            clipfracs.append(float(pg_clipfrac.detach().item()))
            kls.append(float(ppo_kl.detach().item()))

        grad_norm = float(torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0).item())
        grad_norms.append(grad_norm)
        optimizer.step()
        losses.append(step_loss_val)

    lora_b_sq = 0.0
    for name, param in model.named_parameters():
        if param.requires_grad and "lora_B" in name:
            lora_b_sq += float(torch.sum(param.detach().float() ** 2).item())

    model.save_pretrained(str(output_dir))
    peak_vram_mb = (
        float(torch.cuda.max_memory_allocated(device) / (1024 * 1024))
        if device.type == "cuda"
        else 0.0
    )
    nonzero_adv = float((batch["advantages"].abs().max(dim=-1).values > 1e-8).float().mean().item())
    metrics = dict(
        completed_steps=max_steps,
        train_loss=sum(losses) / max(1, len(losses)),
        first_step_loss=losses[0],
        final_step_loss=losses[-1],
        mean_grad_norm=sum(grad_norms) / max(1, len(grad_norms)),
        lora_b_l2_norm=math.sqrt(lora_b_sq),
        nonzero_advantage_fraction=nonzero_adv,
        pg_clipfrac=sum(clipfracs) / max(1, len(clipfracs)),
        ppo_kl=sum(kls) / max(1, len(kls)),
        peak_vram_mb=peak_vram_mb,
        used_verl_dataproto=1.0,
    )
    (output_dir / "train_metrics.json").write_text(
        json.dumps(metrics, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return metrics


def main() -> None:
    if len(sys.argv) < 2:
        raise SystemExit("Usage: run_verl_worker.py <verl_job.json>")
    metrics = run_verl_job(Path(sys.argv[1]))
    print(json.dumps(metrics, sort_keys=True))


if __name__ == "__main__":
    main()
