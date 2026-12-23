"""Run Hybrid Harness <-> Model (G0_NO_JEV / G0-G4) ablations & optionally OOD eval.

Reads cloud API credentials from CORSI_MODEL_ENV_FILE (or ~/projects/model.env / ./.env).
Produces per-group `ablation_group_summary.json` plus merged `ablation_summary.{json,md}`.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from copy import deepcopy
from pathlib import Path

import yaml

from corsi.kernel.assembly import create_run, resume_run
from corsi.kernel.evaluation.facts import EvaluationRecorder
from corsi.kernel.recipe import load_recipe
from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


def _load_env_file_if_needed() -> str | None:
    candidates = [
        os.environ.get("CORSI_MODEL_ENV_FILE"),
        str(Path.home() / "projects" / "model.env"),
        str(Path.cwd() / "model.env"),
        str(Path.cwd() / ".env"),
    ]
    for raw in candidates:
        if not raw:
            continue
        p = Path(raw).expanduser()
        if not p.is_file():
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, v = stripped.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v
        return str(p)
    return None


def _ensure_api_credentials() -> None:
    missing = [
        k
        for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "MODEL_NAME", "WORKER_MODEL_NAME")
        if not os.environ.get(k, "").strip()
    ]
    if missing:
        raise RuntimeError(
            "Missing required cloud API environment variables: "
            + ", ".join(missing)
            + ". Set CORSI_MODEL_ENV_FILE=/path/to/model.env or export them directly."
        )


def _extract_test_telemetry(audit_report: dict) -> dict:
    items = list(audit_report.get("items") or ())
    solved_ids = sorted(
        item["task_id"]
        for item in items
        if float((item.get("scores") or {}).get("correct", 0.0)) >= 0.5
    )
    gate_calls = 0
    fallback_errors = 0
    shell_calls = 0
    hook_counts = {"before_tool": 0, "after_tool": 0, "before_final": 0}
    latencies: list[float] = []
    turns: list[int] = []
    e2e_secs: list[float] = []
    llm_secs: list[float] = []
    for item in items:
        for call in item.get("calls") or ():
            if call.get("stage") != "execute":
                continue
            if isinstance(call.get("elapsed"), (int, float)):
                e2e_secs.append(float(call["elapsed"]))
            out = (call.get("result") or {}).get("output") or {}
            if not isinstance(out, dict):
                continue
            jev = out.get("jev_telemetry") or {}
            gate_calls += int(jev.get("gate_calls", 0))
            fallback_errors += int(jev.get("fallback_errors", 0))
            if jev.get("gate_calls", 0) > 0 and isinstance(jev.get("mean_latency_ms"), (int, float)):
                latencies.append(float(jev["mean_latency_ms"]))
            usage = out.get("usage") or {}
            if isinstance(usage.get("llm_calls"), (int, float)):
                turns.append(int(usage["llm_calls"]))
            if isinstance(usage.get("latency_ms"), (int, float)):
                llm_secs.append(float(usage["latency_ms"]) / 1000.0)
            for step in out.get("trace") or ():
                if not isinstance(step, dict):
                    continue
                rec = step.get("record") if step.get("type") == "runtime_event" else step
                if not isinstance(rec, dict):
                    continue
                kind = rec.get("kind") or rec.get("event")
                if kind == "tool_call" or step.get("type") == "tool_call":
                    shell_calls += 1
                elif kind == "jev_gate_decision":
                    hook = str(rec.get("hook") or "before_final")
                    hook_counts[hook] = hook_counts.get(hook, 0) + 1
    e2e_sorted = sorted(e2e_secs)
    n_e2e = len(e2e_sorted)
    return {
        "solved_ids": solved_ids,
        "gate_calls": gate_calls,
        "hook_counts": hook_counts,
        "shell_calls": shell_calls,
        "fallback_errors": fallback_errors,
        "timr": (fallback_errors / gate_calls) if gate_calls else 0.0,
        "mean_jev_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        "mean_turns": round(sum(turns) / len(turns), 2) if turns else 0.0,
        "mean_task_e2e_s": round(sum(e2e_sorted) / n_e2e, 2) if n_e2e else 0.0,
        "p50_task_e2e_s": round(e2e_sorted[n_e2e // 2], 2) if n_e2e else 0.0,
        "p95_task_e2e_s": round(e2e_sorted[min(n_e2e - 1, int(n_e2e * 0.95))], 2) if n_e2e else 0.0,
        "mean_llm_api_s": round(sum(llm_secs) / len(llm_secs), 2) if llm_secs else 0.0,
    }


def _evaluate_hotpotqa_ood(
    *,
    run_dir: Path,
    selected_version: str,
    base_recipe_cfg: dict,
    hotpotqa_manifest: Path,
) -> dict:
    ood_root = run_dir / "ood_hotpotqa"
    ood_source = ood_root / "selected_source"
    if not ood_source.exists():
        snap_store = SnapshotStore(run_dir, FileRules(lambda _: True, "read"), create=False)
        snap_obj = snap_store.load(selected_version)
        with snap_store.materialize(snap_obj) as materialized:
            shutil.copytree(materialized, ood_source)

    target_cfg = deepcopy(base_recipe_cfg["target"])
    target_cfg["source"] = str(ood_source.resolve())
    ood_recipe = {
        "name": f"{base_recipe_cfg['name']}-hotpotqa-ood",
        "target": target_cfg,
        "scope": {
            "editable": [],
            "readonly": list(base_recipe_cfg["scope"].get("editable") or [])
            + list(base_recipe_cfg["scope"].get("readonly") or []),
            "no_access": list(base_recipe_cfg["scope"].get("no_access") or []),
        },
        "orchestrator": {"use": "evaluation", "config": {}, "operators": {}},
        "evaluation": {
            "primary_metric": "f1",
            "repetitions": 1,
            "execution_timeout": 420,
            "grading_timeout": 10,
            "total_timeout": 7200,
            "benchmark": {
                "module": "corsi.adapters.benchmark.hotpotqa.benchmark",
                "name": "HotpotQA",
                "config": {"manifest": str(hotpotqa_manifest.resolve())},
            },
        },
        "loop": {
            "max_attempts": 0,
            "run_seed": base_recipe_cfg["loop"].get("run_seed", 42),
            "stage_timeout": 3600,
            "max_retries": 0,
            "total_timeout": 7200,
        },
    }
    ood_recipe_path = ood_root / "recipe.yaml"
    ood_recipe_path.parent.mkdir(parents=True, exist_ok=True)
    ood_recipe_path.write_text(yaml.safe_dump(ood_recipe, sort_keys=False), encoding="utf-8")
    resolved_ood = load_recipe(ood_recipe_path, validation_timeout=60)

    ood_run_dir = ood_root / "run_out"
    ctx = (
        resume_run(ood_run_dir, recipe=resolved_ood)
        if (ood_run_dir / "runtime").is_dir() and any((ood_run_dir / "runtime").iterdir())
        else create_run(resolved_ood, run_dir=ood_run_dir)
    )
    with ctx as prepared:
        prepared.evaluate_frozen()
        facts = EvaluationRecorder(prepared._kernel.archive, invocation="manual").load("frozen-test")
        report = facts[-1]["report"]
    return {
        "metrics": report.get("metrics", {}),
        "telemetry": _extract_test_telemetry(report),
        "complete": report.get("complete", False),
    }


def _sum_gpu_hours(run_dir: Path, usage_summary: dict | None = None) -> float:
    total_gpu_h = 0.0
    for p in run_dir.glob("executions/*/artifacts/trainer-receipt-*.json"):
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
            cu = rec.get("compute_usage") or {}
            if "gpu_hours" in cu:
                total_gpu_h += float(cu.get("gpu_hours", 0.0))
            elif "gpu_seconds" in cu:
                total_gpu_h += float(cu.get("gpu_seconds", 0.0)) / 3600.0
        except Exception:
            pass
    if total_gpu_h == 0.0 and isinstance(usage_summary, dict):
        total_gpu_h = float(usage_summary.get("training_gpu_hours", 0.0) or 0.0)
    return round(total_gpu_h, 4)


def _ensure_no_jev_train_baseline(work_dir: Path, manifest: dict) -> Path | None:
    raw_target = manifest.get("no_jev_train_baseline")
    if not raw_target:
        return None
    out_path = Path(raw_target)
    if out_path.is_file():
        return out_path
    g0_recipe_raw = (manifest.get("recipes") or {}).get("G0_NO_JEV")
    if not g0_recipe_raw:
        return None
    resolved = load_recipe(Path(g0_recipe_raw), validation_timeout=60)
    run_dir = work_dir / "run_g0_no_jev_train_ref"
    ctx = (
        resume_run(run_dir, recipe=resolved)
        if (run_dir / "runtime").is_dir() and any((run_dir / "runtime").iterdir())
        else create_run(resolved, run_dir=run_dir)
    )
    with ctx as prepared:
        report = prepared.evaluate(
            prepared.root_id, "train", evaluation_id="train-no-jev-baseline"
        )
    tasks_map: dict[str, dict] = {}
    solved_ids: list[str] = []
    for item in report.get("items") or ():
        tid = str(item.get("task_id") or "")
        sc = item.get("scores") or {}
        em = float(sc.get("exact_match", sc.get("correct", 0.0)) or 0.0)
        f1 = float(sc.get("f1", 0.0) or 0.0)
        tasks_map[tid] = dict(exact_match=em, f1=f1, tokens=sc.get("tokens", 0))
        if em >= 0.5:
            solved_ids.append(tid)
    payload = dict(
        split="train",
        source="G0_NO_JEV",
        solved_count=len(solved_ids),
        total_count=len(tasks_map),
        solved_ids=sorted(solved_ids),
        tasks=tasks_map,
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    print(
        f"[TRAIN BASELINE] G0_NO_JEV Train EM={len(solved_ids)}/{len(tasks_map)} -> {out_path}",
        flush=True,
    )
    return out_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Run hybrid H<->M co-evolution ablations")
    parser.add_argument("--work-dir", default="./local_runs/hybrid_coevolution_m4")
    parser.add_argument(
        "--groups",
        nargs="+",
        default=["G0_NO_JEV", "G0", "G1", "G2", "G3", "G4"],
    )
    parser.add_argument("--skip-ood", action="store_true")
    args = parser.parse_args()

    loaded_env = _load_env_file_if_needed()
    if loaded_env:
        print(f"Loaded environment from {loaded_env}")
    _ensure_api_credentials()

    work_dir = Path(args.work_dir).resolve()
    manifest = json.loads((work_dir / "ablation_manifest.json").read_text(encoding="utf-8"))
    _ensure_no_jev_train_baseline(work_dir, manifest)
    benchmark_name = manifest.get("benchmark", "local_corpus_hotpotqa")
    ood_raw = manifest.get("hotpotqa_manifest")
    hotpotqa_manifest = Path(ood_raw) if ood_raw else None

    rows: list[dict] = []
    baseline_solved: set[str] | None = None
    for ref_group in ("G0", "G0_NO_JEV"):
        ref_file = work_dir / f"run_{ref_group.lower()}" / "ablation_group_summary.json"
        if ref_group not in args.groups and ref_file.is_file():
            ref_data = json.loads(ref_file.read_text(encoding="utf-8"))
            telem_key = "primary_telemetry" if "primary_telemetry" in ref_data else "searchqa_telemetry"
            baseline_solved = set((ref_data.get(telem_key) or {}).get("solved_ids") or ())
            break

    for group in args.groups:
        recipe_path = Path(manifest["recipes"][group])
        resolved = load_recipe(recipe_path, validation_timeout=60)
        run_dir = work_dir / f"run_{group.lower()}"
        t0 = time.monotonic()
        ctx = (
            resume_run(run_dir, recipe=resolved)
            if (run_dir / "runtime").is_dir() and any((run_dir / "runtime").iterdir())
            else create_run(resolved, run_dir=run_dir)
        )
        with ctx as prepared:
            result = prepared.run()
            selected_id = result["selected_version"]
            audit = prepared.audit(selected_id)

        elapsed = round(time.monotonic() - t0, 2)
        telem = _extract_test_telemetry(audit)
        solved_set = set(telem["solved_ids"])
        if group == "G0":
            baseline_solved = solved_set
        elif group == "G0_NO_JEV" and baseline_solved is None:
            baseline_solved = solved_set
        retention_vs_g0 = (
            round(len(baseline_solved & solved_set) / len(baseline_solved), 4)
            if baseline_solved
            else None
        )

        ood = None
        if not args.skip_ood and hotpotqa_manifest is not None:
            ood = _evaluate_hotpotqa_ood(
                run_dir=run_dir,
                selected_version=selected_id,
                base_recipe_cfg=resolved.config,
                hotpotqa_manifest=hotpotqa_manifest,
            )

        summary_row = {
            "group": group,
            "benchmark": benchmark_name,
            "status": result.get("status"),
            "elapsed_sec": elapsed,
            "selected_version": selected_id,
            "versions_count": len(result.get("versions") or ()),
            "primary_test": audit.get("metrics", {}),
            "primary_telemetry": telem,
            "retention_vs_g0": retention_vs_g0,
            "hotpotqa_ood": ood,
            "training_gpu_hours": _sum_gpu_hours(run_dir, result.get("usage")),
            "usage": result.get("usage"),
        }
        rows.append(summary_row)
        (run_dir / "ablation_group_summary.json").write_text(
            json.dumps(summary_row, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(json.dumps(summary_row, indent=2, ensure_ascii=False), flush=True)

    merged_rows: list[dict] = []
    for g in ("G0_NO_JEV", "G0", "G1", "G2", "G3", "G3_SMOKE", "G4", "G4_ROUTER"):
        p = work_dir / f"run_{g.lower()}" / "ablation_group_summary.json"
        if p.is_file():
            merged_rows.append(json.loads(p.read_text(encoding="utf-8")))
    rows = merged_rows or rows

    out_json = work_dir / "ablation_summary.json"
    out_json.write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")

    md_lines = [
        f"# Hybrid Harness <-> Model Co-Evolution Ablation Summary ({benchmark_name})",
        "",
        "| Group | EM | F1 | Retention | Mean Tokens | Mean Turns | E2E Time (mean/p50/p95 s) | Shell Calls | JEV Calls (bt/at/bf) | TIMR | JEV Latency (ms) | GPU-Hours |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for r in rows:
        pm = r.get("primary_test") or r.get("searchqa_test") or {}
        st = r.get("primary_telemetry") or r.get("searchqa_telemetry") or {}
        hc = st.get("hook_counts") or {}
        jev_desc = (
            f"{st.get('gate_calls', 0)} "
            f"({hc.get('before_tool', 0)}/{hc.get('after_tool', 0)}/{hc.get('before_final', 0)})"
        )
        e2e_desc = f"{st.get('mean_task_e2e_s', 0):.1f}/{st.get('p50_task_e2e_s', 0):.1f}/{st.get('p95_task_e2e_s', 0):.1f}"
        ret = f"{r['retention_vs_g0']*100:.1f}%" if r.get("retention_vs_g0") is not None else "-"
        em_val = pm.get("exact_match", pm.get("correct", 0))
        md_lines.append(
            f"| {r['group']} | {em_val:.4f} | {pm.get('f1', 0):.4f} | {ret} | "
            f"{pm.get('tokens', 0):.1f} | {st.get('mean_turns', 0):.2f} | {e2e_desc} | {st.get('shell_calls', 0)} | "
            f"{jev_desc} | {st.get('timr', 0):.4f} | {st.get('mean_jev_latency_ms', 0):.1f} | "
            f"{r.get('training_gpu_hours', 0):.4f} |"
        )
    (work_dir / "ablation_summary.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
