"""End-to-end smoke validation for autoregressive CausalLM training with `verl` inside Co-RSI."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from corsi.adapters.target.causal_lm import LocalCausalChatTarget
from corsi.adapters.trainer.verl_agent_rl import VerlAgentRLTrainerAdapter
from corsi.algorithm.model_harness_rsi.model_data import build_verl_rollout_records
from corsi.contracts.model_rsi import ModelRef, TrainRecipeConfig
from corsi.substrate.storage.blob_store import BlobStore, ModelCatalog
from corsi.substrate.storage.decontaminate import DecontaminationGuard
from corsi.substrate.storage.snapshot_store import FileRules, FileState, SnapshotStore, build_snapshot


@dataclass(frozen=True)
class _SmokeTask:
    task_id: str
    split: str
    public_input: dict[str, Any]
    expected_answer: str
    repetition: int = 0


def _normalize_ans(text: str) -> str:
    m = re.findall(r"<answer>(.*?)</answer>", text, flags=re.IGNORECASE | re.DOTALL)
    cand = m[-1] if m else text.strip().splitlines()[-1] if text.strip() else ""
    return re.sub(r"[^a-z0-9]+", " ", cand.lower()).strip()


def _default_tasks() -> tuple[list[_SmokeTask], list[_SmokeTask]]:
    train_specs = [
        ("t1", "Compute 17 * 23 + 19. Reply concisely inside <answer>...</answer>.", "410"),
        ("t2", "A shop sells 3 notebooks at $7 each and 4 pens at $3 each. What is the total cost in dollars? Reply concisely inside <answer>...</answer>.", "33"),
        ("t3", "Which planet is known as the Red Planet? Reply concisely inside <answer>...</answer>.", "Mars"),
        ("t4", "What chemical symbol represents water? Reply concisely inside <answer>...</answer>.", "H2O"),
    ]
    val_specs = [
        ("v1", "What is the capital city of Japan? Reply concisely inside <answer>...</answer>.", "Tokyo"),
        ("v2", "What is 9 multiplied by 6? Reply concisely inside <answer>...</answer>.", "54"),
    ]
    train = [_SmokeTask(tid, "train", {"prompt": p}, ans) for tid, p, ans in train_specs]
    val = [_SmokeTask(tid, "val", {"prompt": p}, ans) for tid, p, ans in val_specs]
    return train, val


def run_smoke(
    *,
    work_dir: Path,
    base_model: str,
    verl_python: str,
    backend: str = "hf_causal_lm",
    max_steps: int = 3,
    group_size: int = 2,
    temperature: float = 0.7,
    max_tokens: int = 48,
) -> dict[str, Any]:
    work_dir.mkdir(parents=True, exist_ok=True)
    blob_dir = work_dir / "blobs"
    blob_store = BlobStore(blob_dir)
    catalog = ModelCatalog(work_dir / "model_catalog.json", blob_store=blob_store)
    snap_store = SnapshotStore(work_dir, FileRules(lambda _: True, "smoke"), create=True)

    train_tasks, val_tasks = _default_tasks()
    decontam = DecontaminationGuard.from_tasks(
        [
            dict(task_id=t.task_id, split=t.split, prompt=t.public_input["prompt"])
            for t in val_tasks
        ]
    )

    seed_ref = ModelRef(
        model_id="qwen3.5-4b-causal-seed",
        base_model=base_model,
        format="hf_full_safetensors",
        inference_protocol="openai_chat",
        lineage_op="seed",
    )
    seed_snap = snap_store.save(
        build_snapshot({"model/checkpoint_ref.json": FileState(seed_ref.to_bytes())})
    )
    catalog.register(seed_ref, snapshot_id=seed_snap.snapshot_id, promoted=True)

    target_cfg = dict(
        blob_store_dir=str(blob_dir),
        backend=backend,
        max_tokens=max_tokens,
        temperature=0.0,
        disable_thinking=True,
        release_vram_on_exit=True,
        capture_rl_trajectories=True,
    )

    # 1. Base Val evaluation
    val_target_base = LocalCausalChatTarget.from_runtime(
        target_cfg, dict(directory=str(work_dir), run_id="verl-smoke")
    )
    base_val_results = []
    with val_target_base.bind_snapshot(seed_snap.snapshot_id, "val"):
        for task in val_tasks:
            res = val_target_base.execute(seed_snap.snapshot_id, task, timeout=120.0)
            pred = res["output"]["answer"]
            em = 1.0 if _normalize_ans(pred) == _normalize_ans(task.expected_answer) else 0.0
            base_val_results.append(dict(task_id=task.task_id, answer=pred, em=em))

    # 2. Train rollouts with temperature sampling via ModelGateway
    rollout_cfg = dict(target_cfg, temperature=temperature)
    rollout_target = LocalCausalChatTarget.from_runtime(
        rollout_cfg, dict(directory=str(work_dir), run_id="verl-smoke")
    )
    all_gateway_trajs: list[dict[str, Any]] = []
    rewards_by_session: dict[str, float] = {}
    task_ids_by_session: dict[str, str] = {}
    prompts_by_session: dict[str, str] = {}
    with rollout_target.bind_snapshot(seed_snap.snapshot_id, "train"):
        for task in train_tasks:
            for rep in range(group_size):
                rep_task = _SmokeTask(
                    task_id=task.task_id,
                    split="train",
                    public_input=task.public_input,
                    expected_answer=task.expected_answer,
                    repetition=rep,
                )
                res = rollout_target.execute(seed_snap.snapshot_id, rep_task, timeout=120.0)
                out = res["output"]
                sid = out["session_id"]
                em = 1.0 if _normalize_ans(out["answer"]) == _normalize_ans(task.expected_answer) else 0.0
                # Dense reward shaping (EM + format + mild conciseness preference) for non-zero GRPO signal.
                fmt_bonus = 0.2 if "<answer>" in out["answer"].lower() else 0.0
                comp_tokens = sum(
                    len(r.get("completion_token_ids") or [])
                    for r in (out.get("rl_trajectories") or [])
                )
                rewards_by_session[sid] = em + fmt_bonus - 0.005 * float(comp_tokens)
                task_ids_by_session[sid] = task.task_id
                prompts_by_session[sid] = task.public_input["prompt"]
                all_gateway_trajs.extend(out.get("rl_trajectories") or [])

    rollout_records = build_verl_rollout_records(
        all_gateway_trajs,
        rewards_by_session=rewards_by_session,
        task_ids_by_session=task_ids_by_session,
        prompts_by_session=prompts_by_session,
    )
    clean_records, decontam_receipt = decontam.filter_records(rollout_records)

    # 3. VerlAgentRLTrainerAdapter training (2-5 steps on GPU)
    worker_script = str(Path(__file__).resolve().with_name("run_verl_worker.py"))
    trainer = VerlAgentRLTrainerAdapter(
        blob_store_dir=str(blob_dir),
        runner_command=[verl_python, worker_script],
        checkpoint_root=str(work_dir / "trainer_checkpoints"),
    )
    recipe = TrainRecipeConfig(
        method="agentic_grpo",
        finetune_type="lora",
        learning_rate=5e-6,
        global_batch_size=len(clean_records),
        max_steps=max_steps,
        early_stop_train_holdout_ratio=0.0,
        lora_rank=8,
        lora_alpha=16,
        rl_kl_ref_coef=0.02,
        extra_knobs={"tis_clip_max": 5.0},
    )
    t0 = time.monotonic()
    train_result = trainer.train(
        parent_ref=seed_ref,
        records=clean_records,
        recipe_config=recipe,
        output_model_id="qwen3.5-4b-verl-smoke-step1",
        decontamination_receipt=decontam_receipt,
    )
    train_elapsed_s = round(time.monotonic() - t0, 3)

    # 4. Register new lightweight ModelRef snapshot and hot-reload via bind_snapshot
    new_snap = snap_store.save(
        build_snapshot({"model/checkpoint_ref.json": FileState(train_result.model_ref.to_bytes())})
    )
    catalog.register(train_result.model_ref, snapshot_id=new_snap.snapshot_id, promoted=True)

    val_target_after = LocalCausalChatTarget.from_runtime(
        target_cfg, dict(directory=str(work_dir), run_id="verl-smoke")
    )
    after_val_results = []
    with val_target_after.bind_snapshot(new_snap.snapshot_id, "val_after"):
        for task in val_tasks:
            res = val_target_after.execute(new_snap.snapshot_id, task, timeout=120.0)
            pred = res["output"]["answer"]
            em = 1.0 if _normalize_ans(pred) == _normalize_ans(task.expected_answer) else 0.0
            after_val_results.append(dict(task_id=task.task_id, answer=pred, em=em))

    summary = dict(
        base_model=base_model,
        backend=backend,
        verl_python=verl_python,
        rollout_count=len(clean_records),
        prefix_all_valid=all(bool(r.get("prefix_continuity_valid")) for r in all_gateway_trajs),
        decontamination_removed=decontam_receipt.removed_count,
        train_elapsed_s=train_elapsed_s,
        completed_steps=train_result.completed_steps,
        train_loss=train_result.train_loss,
        peak_vram_mb=train_result.compute_usage.peak_vram_mb,
        gpu_seconds=train_result.compute_usage.gpu_seconds,
        metrics=train_result.metrics,
        output_model_ref=train_result.model_ref.to_dict(),
        base_val=base_val_results,
        after_val=after_val_results,
    )
    (work_dir / "verl_e2e_smoke_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Co-RSI autoregressive LM + verl E2E smoke")
    parser.add_argument("--work-dir", default="./local_runs/causal_verl_smoke")
    parser.add_argument("--base-model", default="/root/projects/Co-RSI/models/Qwen3.5-4B")
    parser.add_argument("--verl-python", default=sys.executable)
    parser.add_argument("--backend", default="hf_causal_lm", choices=["hf_causal_lm", "mock_causal_lm"])
    parser.add_argument("--max-steps", type=int, default=3)
    parser.add_argument("--group-size", type=int, default=2)
    args = parser.parse_args()
    summary = run_smoke(
        work_dir=Path(args.work_dir).resolve(),
        base_model=args.base_model,
        verl_python=args.verl_python,
        backend=args.backend,
        max_steps=args.max_steps,
        group_size=args.group_size,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
