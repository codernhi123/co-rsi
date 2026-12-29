# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Run PersonaMem-v2 Stage 2A 3-mode RSI evolution and Stage 2B 3x Val selection + 3x Test evaluation."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from corsi.adapters.benchmark.judge.checks import EvaluationPlan, evaluate
from corsi.adapters.benchmark.judge.client import OpenAICompatJudge
from corsi.adapters.benchmark.judge.evidence import collect
from corsi.adapters.benchmark.judge.planning import unpack
from corsi.adapters.benchmark.personamem.benchmark import PersonaMemBenchmark
from corsi.adapters.target.personamem import PersonaMemTarget
from corsi.contracts.benchmark import Task
from corsi.report.reporting import read_report
from corsi.substrate.preparation import PreparationContext, ScoringContext
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

PM2_ID_LEAK_RE = re.compile(r"\bpm2-\d+\b", re.IGNORECASE)


@dataclass(frozen=True)
class SplitEvalSpec:
    """Immutable inputs for a repeated split evaluation on one frozen snapshot."""

    snapshot_id: str
    policy_sha: str
    split_label: str
    task_ids: tuple[str, ...]
    repetitions: int = 3
    need_judge: bool = False


@dataclass(frozen=True)
class EvalResources:
    """Shared dataset, manifest, and endpoint bindings for Stage 2B evaluation."""

    work_dir: Path
    dataset_path: Path
    dataset_sha: str
    manifest_sha: str
    manifest_rows: dict[str, Any]
    root_id: str
    student_cfg: dict[str, Any]
    judge_client: OpenAICompatJudge | None
    judge_model: str
    parallelism: int = 8


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _export_pool_snapshots(
    run_dir: Path, root_id: str, yard_store: SnapshotStore, out_root: Path, mode: str
) -> list[dict[str, Any]]:
    rep = read_report(run_dir)
    accepted_ids = [root_id]
    for entry in rep.get("accepted_versions") or ():
        sid = entry.get("snapshot_id") if isinstance(entry, dict) else str(entry)
        if sid and sid not in accepted_ids:
            accepted_ids.append(sid)
    src_store = SnapshotStore(run_dir, FileRules(lambda _: True, "export"), create=False)
    exported = []
    for idx, sid in enumerate(accepted_ids):
        snap = src_store.load(sid)
        yard_store.save(snap)
        pol_file = snap.files.get("policy.md")
        pol_bytes = pol_file.content if pol_file is not None else b""
        pol_text = pol_bytes.decode("utf-8")
        leaks = sorted(set(PM2_ID_LEAK_RE.findall(pol_text)))
        if leaks:
            raise RuntimeError(f"Snapshot {sid} leaked task IDs: {leaks}")
        snap_dir = out_root / f"{mode}_{idx:02d}_{sid[:12]}"
        snap_dir.mkdir(parents=True, exist_ok=True)
        (snap_dir / "policy.md").write_bytes(pol_bytes)
        exported.append(
            {
                "mode": mode,
                "snapshot_id": sid,
                "accepted_order": idx,
                "policy_sha256": hashlib.sha256(pol_bytes).hexdigest(),
                "policy_chars": len(pol_text),
            }
        )
    return exported


def run_stage2a_mode(
    mode: str, recipe_path: Path, work_dir: Path, root_id: str, yard_store: SnapshotStore
) -> dict[str, Any]:
    """Run or resume Stage 2A RSI evolution for one reward mode via `python -B -m corsi run`."""
    run_dir = work_dir / "runs" / f"run_{mode}"
    logs_dir = work_dir / "runs/logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    is_resume = run_dir.is_dir() and (run_dir / "archive.jsonl").is_file()
    cmd = (
        [sys.executable, "-B", "-m", "corsi", "run", "--format", "json", "--resume", "--output", str(run_dir)]
        if is_resume
        else [
            sys.executable,
            "-B",
            "-m",
            "corsi",
            "run",
            "--format",
            "json",
            "--recipe",
            str(recipe_path),
            "--output",
            str(run_dir),
        ]
    )
    sub_env = dict(os.environ)
    sub_env["PYTHONDONTWRITEBYTECODE"] = "1"
    out_log = logs_dir / f"{mode}.stdout.json"
    err_log = logs_dir / f"{mode}.stderr.log"
    t0 = time.monotonic()
    with out_log.open("w", encoding="utf-8") as out_f, err_log.open("w", encoding="utf-8") as err_f:
        subprocess.run(cmd, stdout=out_f, stderr=err_f, env=sub_env, check=False)
    rep = read_report(run_dir)
    if rep.get("status") != "stopped" or not rep.get("selected_version"):
        raise RuntimeError(f"Stage 2A for {mode} did not finish cleanly: status={rep.get('status')}")
    if rep.get("root_id") != root_id:
        raise RuntimeError(f"Root ID mismatch for {mode}: {rep.get('root_id')} != {root_id}")
    pool = _export_pool_snapshots(run_dir, root_id, yard_store, work_dir / "snapshots", mode)
    return {
        "mode": mode,
        "run_id": rep.get("run_id"),
        "kernel_selected_version": rep.get("selected_version"),
        "accepted_pool": pool,
        "wall_elapsed_s": round(time.monotonic() - t0, 2),
    }


def _execute_one_trial(
    job: tuple[int, str],
    spec: SplitEvalSpec,
    res: EvalResources,
    prep_sub: Path,
    task_map: dict[str, Task],
    target: PersonaMemTarget,
    scorer: Any,
) -> dict[str, Any]:
    rep_idx, tid = job
    out_dir = res.work_dir / "eval_3x/per_policy" / spec.policy_sha[:12] / spec.split_label
    rec_file = out_dir / f"rep{rep_idx}_{tid}.json"
    if rec_file.is_file():
        cached = json.loads(rec_file.read_bytes())
        if not spec.need_judge or float(cached.get("astra_judgment_ready") or 0.0) >= 0.999:
            return cached

    base_task = task_map.get(tid)
    if base_task is None:
        raise KeyError(f"Prepared task {tid!r} missing from {spec.split_label}")
    task_obj = replace(base_task, repetition=rep_idx)
    exec_res = target.execute(spec.snapshot_id, task_obj, timeout=600)
    graded = scorer.grade(
        task_obj,
        dict(exec_res, snapshot_id=spec.snapshot_id, task_id=tid, content_id=task_obj.content_id, repetition=rep_idx),
        timeout=30,
    )
    scores = graded.get("scores") or {}
    output = exec_res.get("output") or {}
    artifacts = exec_res.get("result_artifacts") or {}
    pm_rel = str((artifacts.get("pm_events") or {}).get("path") or "")
    rec: dict[str, Any] = {
        "rep": rep_idx,
        "task_id": tid,
        "snapshot_id": spec.snapshot_id,
        "policy_sha256": spec.policy_sha,
        "submitted_choice": output.get("submitted_choice"),
        "calls": int(output.get("calls") or 0),
        "official_reward": float(scores.get("reward") or 0.0),
    }
    if spec.need_judge:
        if res.judge_client is None:
            raise RuntimeError("Judge client required for Val self/hybrid scoring")
        row_entry = res.manifest_rows.get(tid) or {}
        ev_bytes = (prep_sub / pm_rel).read_bytes()
        ev_col = collect(row_entry.get("evidence") or [], lambda _s, _eb=ev_bytes: _eb)
        plan = EvaluationPlan.create(row_entry.get("plan") or {})
        j_rep = evaluate(plan, ev_col, client=res.judge_client, timeout=1200.0)
        metrics = j_rep.get("metrics") or {}
        rec["astra_qlb"] = float(metrics.get("quality_lower_bound") or 0.0)
        rec["astra_required_pass"] = float(metrics.get("required_pass") or 0.0)
        rec["astra_judgment_ready"] = float(metrics.get("judgment_ready") or 0.0)
    _atomic_write_json(rec_file, rec)
    return rec


def evaluate_repeated_split(spec: SplitEvalSpec, res: EvalResources) -> dict[str, Any]:
    """Evaluate one snapshot across `repetitions` passes on `val` or `test`."""
    yard_dir = res.work_dir / "eval_3x/yardstick"
    prep_sub = yard_dir / f"_prep_{spec.split_label}_{spec.policy_sha[:12]}"
    prep_sub.mkdir(parents=True, exist_ok=True)
    parent_store = SnapshotStore(yard_dir, FileRules(lambda _: True, "pm2-yard"), create=False)
    SnapshotStore(prep_sub, FileRules(lambda _: True, f"pm2-sub-{spec.split_label}")).save(
        parent_store.load(spec.snapshot_id)
    )
    bench_cfg = PersonaMemBenchmark.resolve_config(
        {"dataset_path": str(res.dataset_path), "task_ids": list(spec.task_ids)},
        base_dir=res.work_dir,
    )
    prepared = PersonaMemBenchmark.prepare(
        bench_cfg,
        PreparationContext(prep_sub, f"pm2-3x-{spec.split_label}", spec.split_label, None),
    )
    task_map = {str(item.get("task_id")): Task(**item) for item in prepared.get("tasks") or []}
    target_cfg = PersonaMemTarget.normalize_config(res.student_cfg, base_dir=res.work_dir)
    conditions = (prepared.get("conditions") or {}).get("execution")
    target = PersonaMemTarget.from_runtime(
        target_cfg,
        {"directory": str(prep_sub), "run_id": f"pm2-3x-{spec.split_label}", "conditions": conditions},
    )
    scorer = PersonaMemBenchmark.create(
        prepared,
        ScoringContext(
            prepared, bench_cfg, directory=prep_sub, run_id=f"pm2-3x-{spec.split_label}", root_id=res.root_id
        ),
    )

    jobs = [(rep_idx, tid) for rep_idx in range(spec.repetitions) for tid in spec.task_ids]
    rows: list[dict[str, Any]] = []
    workers = min(res.parallelism, 4 if spec.need_judge else 12)
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = [pool.submit(_execute_one_trial, job, spec, res, prep_sub, task_map, target, scorer) for job in jobs]
        for fut in as_completed(futs):
            rows.append(fut.result())
    return _summarize_split_rows(spec, rows)


def _summarize_split_rows(spec: SplitEvalSpec, rows: list[dict[str, Any]]) -> dict[str, Any]:
    n_tasks = len(spec.task_ids)
    rep_passes = []
    for rep_idx in range(spec.repetitions):
        rep_rows = [row for row in rows if row.get("rep") == rep_idx]
        rep_passes.append(sum(int(float(row.get("official_reward") or 0.0) >= 0.999) for row in rep_rows))
    rep_rates = [round(passes / n_tasks, 4) for passes in rep_passes]
    std_passes = round(statistics.stdev(rep_passes), 4) if len(rep_passes) > 1 else 0.0
    std_rates = round(statistics.stdev(rep_rates), 4) if len(rep_rates) > 1 else 0.0
    summary: dict[str, Any] = {
        "split_label": spec.split_label,
        "snapshot_id": spec.snapshot_id,
        "policy_sha256": spec.policy_sha,
        "rep_passes": rep_passes,
        "mean_passes": round(statistics.mean(rep_passes), 4),
        "sample_std_passes": std_passes,
        "mean_pass_rate": round(statistics.mean(rep_rates), 6),
        "sample_std_pass_rate": std_rates,
        "total_passes": sum(rep_passes),
        "total_trials": spec.repetitions * n_tasks,
    }
    if spec.need_judge:
        summary["mean_astra_qlb"] = round(statistics.mean(float(row.get("astra_qlb") or 0.0) for row in rows), 6)
        summary["mean_astra_required_pass"] = round(
            statistics.mean(float(row.get("astra_required_pass") or 0.0) for row in rows), 6
        )
    return summary


def _select_mode_representative(
    mode: str,
    pool: list[dict[str, Any]],
    val_by_sha: dict[str, dict[str, Any]],
    quality_weight: float,
) -> tuple[dict[str, Any], str]:
    ranked = []
    for meta in pool:
        psha = str(meta.get("policy_sha256"))
        val_sum = val_by_sha.get(psha) or {}
        off_rate = float(val_sum.get("mean_pass_rate") or 0.0)
        qlb = float(val_sum.get("mean_astra_qlb") or 0.0)
        req_pass = float(val_sum.get("mean_astra_required_pass") or 0.0)
        order = int(meta.get("accepted_order") or 0)
        if mode == "official":
            key = (off_rate, order)
            sig = f"official_rate={off_rate:.4f}"
        elif mode == "self":
            # Self mode never reads official_rate during selection.
            key = (req_pass, qlb, order)
            sig = f"required_pass={req_pass:.4f}, qlb={qlb:.4f} (zero official score read)"
        else:
            joint = (1.0 - quality_weight) * off_rate + quality_weight * qlb
            key = (round(joint, 6), off_rate, qlb, order)
            sig = f"joint_3x={joint:.4f}, official_rate={off_rate:.4f}, qlb={qlb:.4f}"
        ranked.append((key, sig, meta))
    ranked.sort(key=lambda item: item[0], reverse=True)
    _, best_sig, best_meta = ranked[0]
    return best_meta, best_sig


def _build_eval_resources(work_dir: Path, meta: dict[str, Any], repetitions_parallelism: int) -> EvalResources:
    ds_path = Path(str(meta.get("dataset_path")))
    manifest_path = Path(str(meta.get("manifest_path")))
    manifest_bytes = manifest_path.read_bytes()
    raw_rows, _ = unpack(json.loads(manifest_bytes))
    manifest_rows = {str((row.get("plan") or {}).get("task_id")): row for row in raw_rows}
    ep = meta.get("endpoints") or {}
    judge_url = os.environ.get(str(ep.get("judge_base_url_env") or "OPENAI_BASE_URL"), "")
    judge_client = (
        OpenAICompatJudge(
            model=str(ep.get("judge_model") or "gpt-6.3-astra"),
            base_url=judge_url,
            api_key_env=str(ep.get("judge_api_key_env") or ep.get("api_key_env") or "OPENAI_API_KEY"),
            temperature=None,
            max_tokens=16384,
            json_mode=True,
            transport_retries=1,
            transport_backoff_s=5.0,
        )
        if judge_url
        else None
    )
    student_cfg = {
        "model": str(ep.get("student_model") or "gemini-3.8-flash"),
        "provider": "openai_compat",
        "base_url_env": str(ep.get("base_url_env") or "OPENAI_BASE_URL"),
        "api_key_env": str(ep.get("api_key_env") or "OPENAI_API_KEY"),
        "policy_file": "policy.md",
        "max_calls": 16,
        "max_output_tokens": 8192,
        "temperature": None,
    }
    return EvalResources(
        work_dir=work_dir,
        dataset_path=ds_path,
        dataset_sha=hashlib.sha256(ds_path.read_bytes()).hexdigest(),
        manifest_sha=hashlib.sha256(manifest_bytes).hexdigest(),
        manifest_rows=manifest_rows,
        root_id=str(meta.get("root_id")),
        student_cfg=student_cfg,
        judge_client=judge_client,
        judge_model=str(ep.get("judge_model") or "gpt-6.3-astra"),
        parallelism=repetitions_parallelism,
    )


def run_ablation(work_dir: Path, modes: tuple[str, ...], repetitions: int = 3, parallelism: int = 8) -> dict[str, Any]:
    """Execute Stage 2A RSI evolution and Stage 2B 3x Val selection + 3x Test evaluation."""
    resolved_work = work_dir.resolve()
    meta = json.loads((resolved_work / "ablation_manifest.json").read_bytes())
    res = _build_eval_resources(resolved_work, meta, parallelism)
    splits = meta.get("splits") or {}
    val_ids = tuple(splits.get("val") or ())
    test_ids = tuple(splits.get("test") or ())
    recipes = meta.get("recipes") or {}

    yard_dir = resolved_work / "eval_3x/yardstick"
    yard_dir.mkdir(parents=True, exist_ok=True)
    yard_store = SnapshotStore(yard_dir, FileRules(lambda _: True, "pm2-yard"))

    val_cache: dict[tuple[str, bool], dict[str, Any]] = {}
    arm_results: dict[str, Any] = {}
    for mode in modes:
        recipe_path = Path(str(recipes.get(mode)))
        recipe_cfg = yaml.safe_load(recipe_path.read_text(encoding="utf-8"))
        q_weight = float(((recipe_cfg.get("reward") or {}).get("quality_weight")) or 0.5)
        stage2a = run_stage2a_mode(mode, recipe_path, resolved_work, res.root_id, yard_store)
        need_judge = mode in ("self", "hybrid")
        val_by_sha: dict[str, dict[str, Any]] = {}
        for item in stage2a.get("accepted_pool") or []:
            psha = str(item.get("policy_sha256"))
            ckey = (psha, need_judge)
            if ckey not in val_cache:
                val_cache[ckey] = evaluate_repeated_split(
                    SplitEvalSpec(str(item.get("snapshot_id")), psha, "val_16", val_ids, repetitions, need_judge),
                    res,
                )
            val_by_sha[psha] = val_cache[ckey]

        best_meta, best_sig = _select_mode_representative(
            mode,
            list(stage2a.get("accepted_pool") or []),
            val_by_sha,
            q_weight,
        )
        _atomic_write_json(
            resolved_work / "eval_3x" / f"selected_{mode}.json",
            {"mode": mode, "selected": best_meta, "selection_signal": best_sig},
        )
        test_sum = evaluate_repeated_split(
            SplitEvalSpec(
                str(best_meta.get("snapshot_id")),
                str(best_meta.get("policy_sha256")),
                "test_20",
                test_ids,
                repetitions,
                False,
            ),
            res,
        )
        arm_results[mode] = {
            "selected_snapshot_id": best_meta.get("snapshot_id"),
            "policy_chars": best_meta.get("policy_chars"),
            "selection_signal": best_sig,
            "val_3x": val_by_sha.get(str(best_meta.get("policy_sha256"))),
            "test_3x": test_sum,
            "stage2a": stage2a,
        }

    final_summary = {"root_id": res.root_id, "repetitions": repetitions, "arms": arm_results}
    _atomic_write_json(resolved_work / "pm2_ablation_summary.json", final_summary)
    return final_summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", type=Path, required=True, help="Prepared study directory")
    parser.add_argument(
        "--modes", nargs="+", choices=("official", "self", "hybrid"), default=["official", "self", "hybrid"]
    )
    parser.add_argument("--repetitions", type=int, default=3, help="Repeated passes for Stage 2B Val and Test")
    parser.add_argument("--parallelism", type=int, default=8)
    args = parser.parse_args()
    run_ablation(args.work_dir, tuple(args.modes), repetitions=args.repetitions, parallelism=args.parallelism)


if __name__ == "__main__":
    main()
