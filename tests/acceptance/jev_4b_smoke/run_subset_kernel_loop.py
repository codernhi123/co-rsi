"""Run Co-RSI Kernel Model-RSI subset loop on a single GPU by overriding the public 4B recipe."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import yaml

from corsi.contracts.model_rsi import ModelRef
from corsi.kernel.assembly import create_run
from corsi.kernel.recipe import load_recipe
from corsi.substrate.storage.blob_store import BlobStore, ModelCatalog
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

BASE_RECIPE_PATH = Path(__file__).resolve().parents[3] / "examples" / "jev_model_rsi" / "jev_4b_model_rsi.yaml"


def build_subset_recipe(
    *,
    ds_dir: Path,
    dev_manifest: Path,
    hjb_root: Path,
    djb_root: Path,
    max_attempts: int,
    max_samples_per_round: int,
    base_recipe_path: Path = BASE_RECIPE_PATH,
) -> dict:
    """Load the public 4B recipe template and apply single-GPU subset smoke overrides."""
    recipe_dict = yaml.safe_load(base_recipe_path.read_text(encoding="utf-8"))
    recipe_dict["name"] = "corsi-jev-4b-subset-validation"
    recipe_dict["target"].pop("kind", None)
    recipe_dict["target"]["source"] = "./workspace_seed"
    recipe_dict.pop("worker", None)

    trainer_cfg = recipe_dict["trainer"]["config"]
    trainer_cfg["data_pool_dir"] = str(ds_dir)
    trainer_cfg.pop("decontamination_index", None)
    trainer_cfg["devices"] = [0]
    trainer_cfg["save_every_steps"] = 40

    recipe_dict["scope"]["no_access"] = ["shared_blobs/**", "**/.env"]

    operators = recipe_dict["orchestrator"]["operators"]
    operators["select"]["config"] = {"cost_metric": "soft_tv_distance"}
    operators["rollout"] = {"use": "full_or_random_sampler", "config": {}}
    operators["diagnose"]["config"].update(
        {
            "min_slice_support": 4,
            "merge_after_promoted_count": 2,
        }
    )
    operators["optimize"]["config"].update(
        {
            "max_synthesized_samples_per_round": 60,
            "max_samples_per_train_run": int(max_samples_per_round),
        }
    )
    operators["filter"]["config"].update(
        {
            "probe_task_count": 12,
            "max_p95_latency_ms": 5000.0,
        }
    )
    operators["gate"]["config"].update(
        {
            "min_gain": 0.0,
            "min_retention": 0.72,
            "max_cost": 5000.0,
            "max_single_slice_drop": 0.45,
        }
    )

    recipe_dict["evaluation"].update(
        {
            "execution_timeout": 60,
            "grading_timeout": 15,
            "total_timeout": 1800,
        }
    )
    recipe_dict["evaluation"]["benchmark"]["config"] = {
        "dev_pool_manifest": str(dev_manifest),
        "official_harness_jev_root": str(hjb_root.resolve()),
        "official_data_jev_root": str(djb_root.resolve()),
        "splits": {"train": 200, "val": 150, "test": 1000},
    }

    recipe_dict["loop"] = {
        "max_attempts": int(max_attempts),
        "run_seed": 20261126,
        "stage_timeout": 2400,
        "stage_overrides": {"optimize": {"timeout": 3600}},
        "max_retries": 1,
        "total_timeout": 28800,
        "budget": {"gpu_hours_limit": 8.0},
    }
    return recipe_dict


def main() -> None:
    parser = argparse.ArgumentParser(description="Run single-GPU Co-RSI Kernel Model-RSI subset loop")
    parser.add_argument("--base-model", default="./models/Qwen3.5-4B")
    parser.add_argument("--dataset-dir", default="./local_runs/jev_blind_eval/datasets")
    parser.add_argument("--hjb-root", default="./benchmarks/HarnessJevBench")
    parser.add_argument("--djb-root", default="./benchmarks/DataJevBench")
    parser.add_argument("--work-dir", default="./local_runs/jev_blind_eval/kernel")
    parser.add_argument("--max-attempts", type=int, default=4)
    parser.add_argument("--max-steps-per-round", type=int, default=120)
    parser.add_argument("--max-samples-per-round", type=int, default=480)
    args = parser.parse_args()

    work_dir = Path(args.work_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    ds_dir = Path(args.dataset_dir).resolve()
    pool_path = ds_dir / "train_pool.jsonl"
    dev_manifest = ds_dir / "jev_dev_manifest.jsonl"
    audit_meta = json.loads((ds_dir / "pool_audit.json").read_text(encoding="utf-8"))
    categories = sorted((audit_meta.get("pool_by_category") or {}).keys())

    ws_seed = work_dir / "workspace_seed"
    (ws_seed / "model").mkdir(parents=True, exist_ok=True)
    (ws_seed / "recipe").mkdir(parents=True, exist_ok=True)
    (ws_seed / "data_pool").mkdir(parents=True, exist_ok=True)

    blob_dir = work_dir / "shared_blobs"
    BlobStore(blob_dir)

    seed_ref = ModelRef(
        model_id="qwen35-4b-seed",
        base_model=str(Path(args.base_model).resolve()),
        format="hf_full_safetensors",
        blob_sha256=None,
        lineage_op="seed",
    )
    (ws_seed / "model" / "checkpoint_ref.json").write_bytes(seed_ref.to_bytes())
    (ws_seed / "recipe" / "data_mixture.yaml").write_text(
        yaml.safe_dump({"weights": {c: 1.0 for c in categories}}, sort_keys=True),
        encoding="utf-8",
    )
    (ws_seed / "recipe" / "synthesis_requests.yaml").write_text("requests: []\n", encoding="utf-8")
    (ws_seed / "recipe" / "train_stage.yaml").write_text(
        yaml.safe_dump(
            {
                "method": "jev_ce_sft",
                "finetune_type": "lora",
                "learning_rate": 1.5e-4,
                "global_batch_size": 4,
                "max_steps": int(args.max_steps_per_round),
                "max_seq_len": 4096,
                "save_every_steps": 40,
                "early_stop_train_holdout_ratio": 0.15,
                "lora_rank": 16,
                "lora_alpha": 32,
                "rl_sft_replay_coef": 0.25,
                "rl_kl_ref_coef": 0.05,
                "ties_density": 0.5,
                "bidirectional_full_attn": True,
                "layout_mode": "flex_twice",
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    (ws_seed / "recipe" / "inference_layout.yaml").write_text(
        "temperature: 1.0\nlayout_mode: flex_twice\nmax_seq_len: 8192\n",
        encoding="utf-8",
    )
    (ws_seed / "data_pool" / "pool_index_summary.json").write_text(
        json.dumps(
            {
                "external_pool_path": str(pool_path),
                "total_samples": int(audit_meta["pool_decontamination"]["kept"]),
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    recipe_dict = build_subset_recipe(
        ds_dir=ds_dir,
        dev_manifest=dev_manifest,
        hjb_root=Path(args.hjb_root),
        djb_root=Path(args.djb_root),
        max_attempts=args.max_attempts,
        max_samples_per_round=args.max_samples_per_round,
    )

    recipe_path = work_dir / "recipe.yaml"
    recipe_path.write_text(yaml.safe_dump(recipe_dict, sort_keys=False), encoding="utf-8")
    resolved = load_recipe(recipe_path, validation_timeout=60)

    run_dir = work_dir / "run_out"
    t0 = time.monotonic()
    with create_run(resolved, run_dir=run_dir) as prepared:
        result = prepared.run()
        selected_id = result["selected_version"]
        snap_store = SnapshotStore(run_dir, FileRules(lambda _: True, "read"), create=False)
        selected_snap = snap_store.load(selected_id)
        selected_ref = ModelRef.from_bytes(selected_snap.files["model/checkpoint_ref.json"].content)

    elapsed = time.monotonic() - t0
    catalog = ModelCatalog(run_dir / "model_catalog.json", blob_store=BlobStore(blob_dir)).read_view()
    receipts = [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(
            run_dir.glob("executions/*/artifacts/trainer-receipt-*.json"),
            key=lambda p: p.stat().st_mtime,
        )
    ]
    vram_state = json.loads((run_dir / "vram_session_state.json").read_text(encoding="utf-8"))

    summary = {
        "elapsed_sec": round(elapsed, 2),
        "status": result.get("status"),
        "selected_version": selected_id,
        "selected_model_ref": json.loads(selected_ref.to_bytes().decode("utf-8")),
        "versions": result.get("versions"),
        "attempts": result.get("attempts"),
        "usage": result.get("usage"),
        "vram_session_state": vram_state,
        "trainer_receipts": [
            {
                "model_id": r["model_ref"]["model_id"],
                "lineage_op": r["model_ref"]["lineage_op"],
                "format": r["model_ref"]["format"],
                "train_loss": r.get("train_loss"),
                "early_stop_metric": r.get("early_stop_metric"),
                "completed_steps": r.get("completed_steps"),
                "compute_usage": r.get("compute_usage"),
                "decontamination": r.get("decontamination"),
            }
            for r in receipts
        ],
        "catalog_entries": [
            {
                "model_id": e.model_ref.model_id,
                "lineage_op": e.model_ref.lineage_op,
                "format": e.model_ref.format,
                "promoted": e.promoted,
                "blob_sha256": e.model_ref.blob_sha256,
                "parent_model_ids": e.model_ref.parent_model_ids,
            }
            for e in catalog.list_entries(promoted_only=False)
        ],
    }
    out_path = work_dir / "kernel_summary.json"
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
