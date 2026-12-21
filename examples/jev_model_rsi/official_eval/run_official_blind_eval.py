"""Run official HarnessJevBench & DataJevBench blind evaluation for Base vs Co-RSI evolved checkpoint."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import corsi
from corsi.contracts.model_rsi import ModelRef
from corsi.substrate.storage.blob_store import BlobStore


def _eval_one_model(
    *,
    tag: str,
    model_id: str,
    model_dir: str,
    peft_adapter_dir: str | None,
    hjb_root: Path,
    djb_root: Path,
    piccolo_root: Path,
    results_dir: Path,
    python_exe: str,
) -> dict:
    engine_path = Path(__file__).resolve().with_name("official_eval_engine.py")
    module_paths = [str(engine_path.parent), str(Path(corsi.__file__).resolve().parents[1])]
    out_root = results_dir / tag
    out_root.mkdir(parents=True, exist_ok=True)

    # 1. HarnessJevBench (295 hard + 30x2 soft views)
    hjb_cfg = {
        "models": {
            model_id: {
                "name": model_id,
                "model_id": model_id,
                "concurrency": 1,
                "engine": "official_eval_engine:HarnessEngine",
                "module_paths": module_paths,
                "options": {
                    "model_dir": model_dir,
                    "peft_adapter_dir": peft_adapter_dir,
                    "piccolo_repo_dir": str(piccolo_root),
                    "device": "cuda:0",
                    "dtype": "bfloat16",
                    "model_id": model_id,
                },
            }
        }
    }
    hjb_cfg_path = out_root / "hjb_config.json"
    hjb_cfg_path.write_text(json.dumps(hjb_cfg, indent=2), encoding="utf-8")
    hjb_out = out_root / "harness"
    if hjb_out.exists():
        shutil.rmtree(hjb_out)

    subprocess.run(
        [
            python_exe,
            "-m",
            "evaluation",
            "predict",
            "--model",
            model_id,
            "--config",
            str(hjb_cfg_path),
            "--output",
            str(hjb_out),
        ],
        cwd=str(hjb_root),
        check=True,
    )
    hjb_hard = json.loads((hjb_out / "scores-hard.json").read_text(encoding="utf-8"))["metrics"]
    hjb_soft = json.loads((hjb_out / "scores-soft.json").read_text(encoding="utf-8"))["metrics"]

    # 2. DataJevBench (500 tasks across D1~D6)
    djb_engine_opts = {
        "factory": "official_eval_engine:DataEngine",
        "factory_options": {
            "model_dir": model_dir,
            "peft_adapter_dir": peft_adapter_dir,
            "piccolo_repo_dir": str(piccolo_root),
            "device": "cuda:0",
            "dtype": "bfloat16",
            "model_id": model_id,
        },
        "source_files": [str(engine_path)],
    }
    djb_settings = {
        "inference_method": "FlexDM flex_twice single-token candidate softmax",
        "input_format": "native Python request dictionary",
        "hardware": "RTX Spark N1X 128GB CUDA bfloat16",
        "retry_policy": "runner --resume for errors",
    }
    djb_opts_path = out_root / "djb_engine_options.json"
    djb_settings_path = out_root / "djb_settings.json"
    djb_opts_path.write_text(json.dumps(djb_engine_opts, indent=2), encoding="utf-8")
    djb_settings_path.write_text(json.dumps(djb_settings, indent=2), encoding="utf-8")
    djb_out = out_root / "data"
    if djb_out.exists():
        shutil.rmtree(djb_out)

    merged_env = {**os.environ, "PYTHONPATH": os.pathsep.join([*module_paths, str(djb_root)])}
    subprocess.run(
        [
            python_exe,
            "-m",
            "datajevbench",
            "run",
            "--engine",
            "datajevbench.predict:create_predict",
            "--engine-options",
            str(djb_opts_path),
            "--settings",
            str(djb_settings_path),
            "--model-id",
            model_id,
            "--model-revision",
            "local",
            "--backend",
            "hf-reference",
            "--backend-revision",
            "corsi-piccolo-protocol",
            "--out",
            str(djb_out),
        ],
        cwd=str(djb_root),
        env=merged_env,
        check=True,
    )
    subprocess.run(
        [python_exe, "-m", "datajevbench", "score", "--run", str(djb_out)],
        cwd=str(djb_root),
        env=merged_env,
        check=True,
    )
    djb_scores = json.loads((djb_out / "scores.json").read_text(encoding="utf-8"))

    return {
        "tag": tag,
        "model_id": model_id,
        "model_dir": model_dir,
        "peft_adapter_dir": peft_adapter_dir,
        "harness_jev_bench": {
            "hard_accuracy": hjb_hard["hard_task_score"],
            "hard_valid_questions": hjb_hard["hard_valid_questions"],
            "soft_tv": hjb_soft["soft_tv_valid_only"],
            "soft_valid": hjb_soft["soft_valid"],
            "soft_rank_eligible": hjb_soft["soft_rank_eligible"],
        },
        "data_jev_bench": {
            "overall_accuracy": djb_scores["overall"]["accuracy"],
            "correct": djb_scores["overall"]["correct"],
            "total": djb_scores["overall"]["total"],
            "valid": djb_scores["overall"]["valid"],
            "ece": djb_scores["overall"]["ece"],
            "brier": djb_scores["overall"]["brier"],
            "by_subset": {
                k: round(float(v["accuracy"]), 4)
                for k, v in sorted((djb_scores.get("by_subset") or {}).items())
            },
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Official HarnessJevBench & DataJevBench blind comparison")
    parser.add_argument("--base-model", default="./models/Qwen3.5-4B")
    parser.add_argument(
        "--kernel-summary",
        default="./local_runs/jev_blind_eval/kernel/kernel_summary.json",
    )
    parser.add_argument(
        "--blob-store",
        default="./local_runs/jev_blind_eval/kernel/shared_blobs",
    )
    parser.add_argument("--hjb-root", default="./benchmarks/HarnessJevBench")
    parser.add_argument("--djb-root", default="./benchmarks/DataJevBench")
    parser.add_argument("--piccolo-root", default="./benchmarks/Piccolo")
    parser.add_argument(
        "--results-dir",
        default="./local_runs/jev_blind_eval/official_eval",
    )
    parser.add_argument("--skip-base", action="store_true")
    args = parser.parse_args()

    results_dir = Path(args.results_dir).resolve()
    results_dir.mkdir(parents=True, exist_ok=True)
    hjb_root = Path(args.hjb_root).resolve()
    djb_root = Path(args.djb_root).resolve()
    piccolo_root = Path(args.piccolo_root).resolve()
    py_exe = sys.executable

    summary: dict[str, object] = {}

    if not args.skip_base:
        summary["qwen35_4b_base"] = _eval_one_model(
            tag="qwen35_4b_base",
            model_id="Qwen3.5-4B-Base",
            model_dir=str(Path(args.base_model).resolve()),
            peft_adapter_dir=None,
            hjb_root=hjb_root,
            djb_root=djb_root,
            piccolo_root=piccolo_root,
            results_dir=results_dir,
            python_exe=py_exe,
        )

    ks = json.loads(Path(args.kernel_summary).read_text(encoding="utf-8"))
    ref_raw = ks["selected_model_ref"]
    ref = ModelRef(**ref_raw)
    blobs = BlobStore(Path(args.blob_store).resolve())
    if ref.blob_sha256 and ref.format == "peft_lora":
        model_dir = ref.base_model
        peft_dir: str | None = str(blobs.resolve(ref.blob_sha256))
    elif ref.blob_sha256 and ref.format == "hf_full_safetensors":
        model_dir = str(blobs.resolve(ref.blob_sha256))
        peft_dir = None
    else:
        model_dir = ref.base_model
        peft_dir = None

    summary["corsi_evolved"] = _eval_one_model(
        tag="corsi_evolved",
        model_id=ref.model_id,
        model_dir=model_dir,
        peft_adapter_dir=peft_dir,
        hjb_root=hjb_root,
        djb_root=djb_root,
        piccolo_root=piccolo_root,
        results_dir=results_dir,
        python_exe=py_exe,
    )

    out_path = results_dir / "official_blind_eval_summary.json"
    out_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
