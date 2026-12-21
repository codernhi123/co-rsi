"""Evaluate promoted snapshots from existing co-evolution runs on a unified Test split.

Reuses each run's exact trained `selected_version` (including its `blob_store_dir` for
trained LoRA/HF JEV weights) inside a formal `SnapshotStore` + `Evaluation` run against
a shared benchmark manifest (e.g., `Test=100`), computing 95% Wilson CIs and paired
McNemar p-values without re-running training.
"""

from __future__ import annotations

import argparse
import json
import math
import shutil
import time
from copy import deepcopy
from pathlib import Path

import yaml

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.evaluation.facts import EvaluationRecorder
from corsi.kernel.recipe import load_recipe
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore
from tests.acceptance.hybrid_coevolution.run_ablation import (
    _ensure_api_credentials,
    _extract_test_telemetry,
    _load_env_file_if_needed,
)


def _wilson_ci(k: int, n: int, z: float = 1.96) -> tuple[float, float]:
    if n <= 0:
        return 0.0, 0.0
    p = k / n
    denom = 1.0 + (z * z) / n
    center = (p + (z * z) / (2.0 * n)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * n)) / n)) / denom
    return max(0.0, center - half), min(1.0, center + half)


def _mcnemar_exact(base_solved: set[str], cand_solved: set[str], universe: set[str]) -> tuple[int, int, float]:
    b = base_solved & universe
    c = cand_solved & universe
    gained = len(c - b)
    lost = len(b - c)
    n = gained + lost
    if n == 0:
        return gained, lost, 1.0
    k = min(gained, lost)
    p = sum(math.comb(n, i) for i in range(k + 1)) * (0.5 ** n) * 2.0
    return gained, lost, min(1.0, p)


def _evaluate_one_snapshot(
    *,
    label: str,
    source_run_dir: Path,
    out_dir: Path,
    target_manifest: Path,
    benchmark_module: str,
    benchmark_name: str,
    mock_eval: bool = False,
) -> dict:
    eval_root = out_dir / f"eval_{label}"
    summary_file = eval_root / "summary.json"
    if summary_file.is_file():
        return json.loads(summary_file.read_text(encoding="utf-8"))

    group_summary_path = source_run_dir / "ablation_group_summary.json"
    group_summary = json.loads(group_summary_path.read_text(encoding="utf-8"))
    selected_id = group_summary["selected_version"]
    group_name = group_summary["group"]

    parent_manifest = json.loads((source_run_dir.parent / "ablation_manifest.json").read_text(encoding="utf-8"))
    if Path(parent_manifest.get("primary_manifest", "")).resolve() == target_manifest.resolve():
        row = {
            "label": label,
            "source_group": group_name,
            "source_run_dir": str(source_run_dir),
            "selected_version": selected_id,
            "elapsed_sec": group_summary.get("elapsed_sec", 0.0),
            "metrics": group_summary.get("primary_test", {}),
            "telemetry": group_summary.get("primary_telemetry", {}),
            "item_scores": {},
            "complete": group_summary.get("status") != "failed",
        }
        eval_root.mkdir(parents=True, exist_ok=True)
        summary_file.write_text(json.dumps(row, indent=2, ensure_ascii=False), encoding="utf-8")
        return row
    base_recipe_path = Path(parent_manifest["recipes"][group_name])
    base_cfg = yaml.safe_load(base_recipe_path.read_text(encoding="utf-8"))

    snapshot_src = eval_root / "selected_source"
    if not snapshot_src.exists():
        snap_store = SnapshotStore(source_run_dir, FileRules(lambda _: True, "read"), create=False)
        snap_obj = snap_store.load(selected_id)
        with snap_store.materialize(snap_obj) as materialized:
            shutil.copytree(materialized, snapshot_src)

    target_cfg = deepcopy(base_cfg["target"])
    target_cfg["source"] = str(snapshot_src.resolve())
    # Keep pointing at the original run's blob store (per-group isolated when present) so fine-tuned JEV weights resolve.
    blob_store_dir = (parent_manifest.get("blob_stores") or {}).get(group_name) or parent_manifest[
        "blob_store_dir"
    ]
    target_cfg["adapter"]["config"]["blob_store_dir"] = str(Path(blob_store_dir).resolve())
    if mock_eval:
        target_cfg["adapter"]["config"]["jev_backend"] = "portable_jev"

    recipe_cfg = {
        "name": f"test-eval-{label.lower()}",
        "target": target_cfg,
        "scope": {
            "editable": [],
            "readonly": list(base_cfg["scope"].get("editable") or [])
            + list(base_cfg["scope"].get("readonly") or []),
            "no_access": list(base_cfg["scope"].get("no_access") or []),
        },
        "orchestrator": {"use": "evaluation", "config": {}, "operators": {}},
        "evaluation": {
            "primary_metric": "f1",
            "repetitions": 1,
            "execution_timeout": 420,
            "grading_timeout": 15,
            "total_timeout": 14400,
            "benchmark": {
                "module": benchmark_module,
                "name": benchmark_name,
                "config": {"manifest": str(target_manifest.resolve())},
            },
        },
        "loop": {
            "max_attempts": 0,
            "run_seed": base_cfg["loop"].get("run_seed", 42),
            "stage_timeout": 7200,
            "max_retries": 0,
            "total_timeout": 14400,
        },
    }
    eval_root.mkdir(parents=True, exist_ok=True)
    recipe_path = eval_root / "recipe.yaml"
    recipe_path.write_text(yaml.safe_dump(recipe_cfg, sort_keys=False), encoding="utf-8")
    resolved = load_recipe(recipe_path, validation_timeout=60)

    run_out = eval_root / "run_out"
    t0 = time.monotonic()
    ctx = (
        resume_run(run_out, recipe=resolved)
        if (run_out / "runtime").is_dir() and any((run_out / "runtime").iterdir())
        else create_run(resolved, run_dir=run_out)
    )
    with ctx as prepared:
        prepared.evaluate_frozen()
        facts = EvaluationRecorder(prepared._kernel.archive, invocation="manual").load("frozen-test")
        report = facts[-1]["report"]
    elapsed = round(time.monotonic() - t0, 2)
    telem = _extract_test_telemetry(report)

    item_scores = {
        it["task_id"]: {
            "correct": float((it.get("scores") or {}).get("correct", 0.0)),
            "f1": float((it.get("scores") or {}).get("f1", 0.0)),
            "tokens": float((it.get("scores") or {}).get("tokens", 0.0)),
        }
        for it in (report.get("items") or ())
    }
    row = {
        "label": label,
        "source_group": group_name,
        "source_run_dir": str(source_run_dir),
        "selected_version": selected_id,
        "elapsed_sec": elapsed,
        "metrics": report.get("metrics", {}),
        "telemetry": telem,
        "item_scores": item_scores,
        "complete": bool(report.get("complete", False)),
    }
    summary_file.write_text(json.dumps(row, indent=2, ensure_ascii=False), encoding="utf-8")
    return row


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate existing promoted snapshots on a unified Test set")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--manifest", required=True, help="Target benchmark manifest.json")
    parser.add_argument(
        "--benchmark-module",
        default="examples.jev_model_rsi.src.local_corpus_benchmark",
    )
    parser.add_argument("--benchmark-name", default="LocalCorpusHotpotQA")
    parser.add_argument(
        "--entry",
        action="append",
        required=True,
        help="LABEL=PATH_TO_SOURCE_RUN_DIR (can be repeated)",
    )
    parser.add_argument("--g0-label", default="P0_G0")
    parser.add_argument("--g1-label", default="P0_G1")
    parser.add_argument("--skip-api-check", action="store_true")
    parser.add_argument("--mock-eval", action="store_true")
    args = parser.parse_args()

    _load_env_file_if_needed()
    if not args.skip_api_check:
        _ensure_api_credentials()

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = Path(args.manifest).resolve()
    test_jsonl = manifest_path.parent / "test.jsonl"
    test_ids = [
        json.loads(ln)["task_id"]
        for ln in test_jsonl.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]
    universe = set(test_ids)
    new_subset = set(test_ids[32:]) if len(test_ids) > 32 else set()

    rows: list[dict] = []
    for raw in args.entry:
        if "=" not in raw:
            raise ValueError(f"Expected LABEL=PATH, got {raw!r}")
        label, run_path = raw.split("=", 1)
        row = _evaluate_one_snapshot(
            label=label.strip(),
            source_run_dir=Path(run_path.strip()).resolve(),
            out_dir=out_dir,
            target_manifest=manifest_path,
            benchmark_module=args.benchmark_module,
            benchmark_name=args.benchmark_name,
            mock_eval=args.mock_eval,
        )
        rows.append(row)
        print(
            f"[EVALUATED] {row['label']}: EM={row['metrics'].get('exact_match', 0):.4f} "
            f"F1={row['metrics'].get('f1', 0):.4f} Tok={row['metrics'].get('tokens', 0):.1f}",
            flush=True,
        )

    by_label = {r["label"]: set(r["telemetry"].get("solved_ids") or ()) for r in rows}
    g0_set = by_label.get(args.g0_label)
    g1_set = by_label.get(args.g1_label)

    enriched: list[dict] = []
    n_total = len(test_ids)
    md = [
        f"# Unified Test Evaluation Summary (N={n_total})",
        "",
        "| Label | EM (k/N) | 95% Wilson CI | New-68 EM | F1 | Mean Tokens | Mean Turns | E2E (mean/p50/p95 s) | Shell | TIMR | p vs G0 | p vs G1 |",
        "| --- | ---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in rows:
        solved = set(r["telemetry"].get("solved_ids") or ()) & universe
        k = len(solved)
        lo, hi = _wilson_ci(k, n_total)
        new_em = (
            round(len(solved & new_subset) / len(new_subset), 4) if new_subset else None
        )
        p_g0 = _mcnemar_exact(g0_set, solved, universe) if g0_set is not None else None
        p_g1 = _mcnemar_exact(g1_set, solved, universe) if g1_set is not None else None
        r_out = dict(
            r,
            n_total=n_total,
            solved_count=k,
            wilson_ci_95=[round(lo, 4), round(hi, 4)],
            new_subset_em=new_em,
            mcnemar_vs_g0=p_g0,
            mcnemar_vs_g1=p_g1,
        )
        enriched.append(r_out)
        pm = r["metrics"]
        st = r["telemetry"]
        e2e = f"{st.get('mean_task_e2e_s', 0):.1f}/{st.get('p50_task_e2e_s', 0):.1f}/{st.get('p95_task_e2e_s', 0):.1f}"
        new_str = f"{new_em:.4f}" if new_em is not None else "-"
        pg0_str = f"{p_g0[2]:.4f} (+{p_g0[0]}/-{p_g0[1]})" if p_g0 else "-"
        pg1_str = f"{p_g1[2]:.4f} (+{p_g1[0]}/-{p_g1[1]})" if p_g1 else "-"
        md.append(
            f"| {r['label']} | {k/n_total:.4f} ({k}/{n_total}) | [{lo:.3f}, {hi:.3f}] | {new_str} | "
            f"{pm.get('f1', 0):.4f} | {pm.get('tokens', 0):.1f} | {st.get('mean_turns', 0):.2f} | "
            f"{e2e} | {st.get('shell_calls', 0)} | {st.get('timr', 0):.4f} | {pg0_str} | {pg1_str} |"
        )

    (out_dir / "test_summary.json").write_text(
        json.dumps(enriched, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (out_dir / "test_summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
