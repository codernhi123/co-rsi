import copy
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from pathlib import Path

import yaml
from dotenv import dotenv_values

from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore


def snapshots_match_files(expected_store_dir: Path, expected_id: str, observed_store_dir: Path, observed_id: str) -> bool:
    """Compare snapshot file contents and executable flags across stores.

    Standalone ``corsi evaluate --from-run`` re-roots the exported snapshot with
    ``parent_id=None``, which legitimately changes ``snapshot_id`` even when the
    file tree is byte-for-byte identical.
    """
    expected = SnapshotStore(expected_store_dir, FileRules(lambda _: True, "verify"), create=False).load(expected_id)
    observed = SnapshotStore(observed_store_dir, FileRules(lambda _: True, "verify"), create=False).load(observed_id)
    if set(observed.files) != set(expected.files):
        return False
    return all(
        observed.files[name].content == expected.files[name].content
        and observed.files[name].executable == expected.files[name].executable
        for name in expected.files
    )


def read_test(directory):
    for path in (directory / "run" / "evaluations").glob("*/*.json"):
        value = json.loads(path.read_text())
        if value.get("kind") == "report":
            report = value["report"]
            if report.get("evaluation_id") == "frozen-test":
                return report
    return None


def provider_receipts(directory):
    costs = []
    count = 0
    for path in (directory / "run" / "agent-outputs").glob("*.json"):
        output = json.loads(path.read_text(), parse_float=Decimal)
        for row in output.get("trace", []):
            if row.get("type") != "model_usage":
                continue
            count += 1
            cost = (row.get("usage") or {}).get("cost")
            if cost is not None:
                costs.append(Decimal(str(cost)))
    for path in (directory / "run" / "executions").glob("*/artifacts/model-*-response.json"):
        response = json.loads(path.read_text(), parse_float=Decimal)
        count += 1
        cost = (response.get("usage_metadata") or {}).get("total_cost")
        if cost is not None:
            costs.append(Decimal(str(cost)))
    return dict(records=count, priced=len(costs), cost=str(sum(costs)))


def summarize_r4(per_task_runs: dict[str, list[dict]], reps: int) -> dict:
    """Summarize multi-rep frozen test outcomes using the FlashRSI >=3/4 solved rule."""
    if reps < 1:
        raise ValueError(f"reps must be >= 1, got {reps}")
    solved_threshold = (reps * 3 + 3) // 4
    per_task = {}
    domains: dict[str, dict] = {}
    total_tasks = len(per_task_runs)
    total_solved = 0
    total_passes = 0
    total_runs = 0
    partial_sum = 0.0

    for task_id in sorted(per_task_runs):
        runs = per_task_runs[task_id]
        scores = [run.get("scores") or {} for run in runs]
        passes = sum(int(bool(score.get("task_completed_correctly", 0))) for score in scores)
        n_runs = len(runs)
        mean_partial = (
            sum(float(score.get("partial_credit", 0.0)) for score in scores) / n_runs if n_runs else 0.0
        )
        solved = passes >= solved_threshold
        per_task[task_id] = {
            "passes": passes,
            "total": n_runs,
            "solved": solved,
            "mean_partial_credit": mean_partial,
        }
        total_solved += int(solved)
        total_passes += passes
        total_runs += n_runs
        partial_sum += mean_partial

        domain = task_id.split(".", 1)[0]
        dom = domains.setdefault(
            domain,
            {"tasks": 0, "solved": 0, "runs_passed": 0, "total_runs": 0, "_partial_sum": 0.0},
        )
        dom["tasks"] += 1
        dom["solved"] += int(solved)
        dom["runs_passed"] += passes
        dom["total_runs"] += n_runs
        dom["_partial_sum"] += mean_partial

    per_domain = {}
    for domain, dom in sorted(domains.items()):
        n_tasks = dom["tasks"]
        n_runs = dom["total_runs"]
        per_domain[domain] = {
            "tasks": n_tasks,
            "solved": dom["solved"],
            "solved_rate": dom["solved"] / n_tasks if n_tasks else 0.0,
            "runs_passed": dom["runs_passed"],
            "total_runs": n_runs,
            "run_pass_rate": dom["runs_passed"] / n_runs if n_runs else 0.0,
            "mean_partial_credit": dom["_partial_sum"] / n_tasks if n_tasks else 0.0,
        }

    return {
        "reps": reps,
        "solved_threshold": solved_threshold,
        "tasks": total_tasks,
        "solved": total_solved,
        "solved_rate": total_solved / total_tasks if total_tasks else 0.0,
        "runs_passed": total_passes,
        "total_runs": total_runs,
        "run_pass_rate": total_passes / total_runs if total_runs else 0.0,
        "mean_partial_credit": partial_sum / total_tasks if total_tasks else 0.0,
        "per_domain": per_domain,
        "per_task": per_task,
    }


def _shard_config(base_cfg: dict, task_id: str, rep: int) -> dict:
    cfg = copy.deepcopy(base_cfg)
    cfg["name"] = f"automationbench-test-{task_id.replace('.', '-')}-r{rep}"
    cfg["loop"]["run_seed"] = int(base_cfg["loop"].get("run_seed", 42)) + rep
    cfg["evaluation"]["benchmark"]["config"]["members"] = {"test": [task_id]}
    return cfg


def main() -> None:
    stage = Path(sys.argv[1]).resolve()
    launch = json.loads((stage / "launch-identity.json").read_text())
    configured = dotenv_values(os.environ["CORSI_MODEL_ENV_FILE"], interpolate=False)
    for key in ("MODEL_NAME", "WORKER_MODEL_NAME", "OPENAI_BASE_URL"):
        if configured.get(key) != launch[key]:
            raise SystemExit(f"{key} changed since evolution launch; stopping before paid Test calls")
    os.environ.update({key: launch[key] for key in ("MODEL_NAME", "WORKER_MODEL_NAME", "OPENAI_BASE_URL")})
    source = stage / "evolution"
    decision = json.loads((source / "reports" / "report.json").read_text())
    assert decision.get("reason") == "wallace_search_done", decision.get("reason")
    assert decision.get("selected_version") and decision.get("root_id")
    versions = {"seed": decision["root_id"]}
    if decision["selected_version"] != decision["root_id"]:
        versions["selected"] = decision["selected_version"]
    manifest = json.loads((stage / "splits.json").read_text())
    all_ids = sorted(manifest["members"]["test"])
    reps = int(os.environ.get("FROZEN_TEST_REPS", "4"))
    workers = int(os.environ.get("TEST_WORKERS", "48"))
    base_cfg = yaml.safe_load((stage / "test-base.yaml").read_text(encoding="utf-8"))
    logs = stage / "test-logs"
    logs.mkdir(exist_ok=True)
    shards_dir = stage / "test-shards"
    shards_dir.mkdir(exist_ok=True)

    def preflight(label):
        output = stage / f"{label}-frozen-preflight"
        if not (output / "input" / "recipe.yaml").is_file():
            preflight_cfg = stage / f"{label}-preflight.yaml"
            preflight_cfg.write_text(
                yaml.safe_dump(_shard_config(base_cfg, all_ids[0], 0), sort_keys=False),
                encoding="utf-8",
            )
            command = [
                sys.executable, "-u", "-B", "-m", "corsi", "prepare",
                "--config", str(preflight_cfg), "--output", str(output), "--offline",
            ]
            if label == "selected":
                command.extend(["--from-run", str(source), "--resources", "prompt,skill,tool,code,config"])
            with (logs / f"{label}-preflight.log").open("a", encoding="utf-8") as log:
                subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=True, env=os.environ)
        expected = SnapshotStore(source / "run", FileRules(lambda _: True, "verify"), create=False).load(versions[label])
        staged = output / "input" / "source"
        observed = {path.relative_to(staged).as_posix(): path for path in staged.rglob("*") if path.is_file()}
        if set(observed) != set(expected.files):
            raise SystemExit(f"Frozen {label} file set differs from its archived snapshot; stopping before paid Test")
        for name, path in observed.items():
            archived = expected.files[name]
            if path.read_bytes() != archived.content or bool(path.stat().st_mode & 0o111) != archived.executable:
                raise SystemExit(f"Frozen {label} file changed: {name}; stopping before paid Test")

    for label in versions:
        preflight(label)

    def evaluate(label, task_id, rep):
        shard_name = f"{label}__{task_id}__r{rep}"
        output = shards_dir / shard_name
        cfg_path = shards_dir / f"{shard_name}.yaml"
        log_path = logs / f"{shard_name}.log"
        report = read_test(output) if output.is_dir() else None
        if report is None or not report.get("complete"):
            if not cfg_path.is_file():
                cfg_path.write_text(
                    yaml.safe_dump(_shard_config(base_cfg, task_id, rep), sort_keys=False),
                    encoding="utf-8",
                )
            command = [sys.executable, "-u", "-B", "-m", "corsi", "evaluate", "--output", str(output), "--offline"]
            if (output / "reports" / "experiment.json").is_file():
                command.append("--resume")
            else:
                command.extend(["--config", str(cfg_path)])
                if label == "selected":
                    command.extend(["--from-run", str(source), "--resources", "prompt,skill,tool,code,config"])
            with log_path.open("a", encoding="utf-8") as log:
                process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=False, env=os.environ)
            report = read_test(output)
            if process.returncode or report is None or not report.get("complete"):
                return label, task_id, rep, {
                    "complete": False,
                    "exit_code": process.returncode,
                    "log": str(log_path),
                }
        rows = {
            item["task_id"]: dict(
                scores=item.get("scores"),
                status=item["status"],
                score_source=item.get("score_source"),
                failure_kind=item.get("failure_kind"),
            )
            for item in report["items"]
        }
        snapshot_ok = snapshots_match_files(source / "run", versions[label], output / "run", report["snapshot_id"])
        if not snapshot_ok or set(rows) != {task_id} or report["planned"] != 1:
            return label, task_id, rep, {
                "complete": False,
                "reason": "Frozen snapshot or task set does not match",
                "expected_snapshot": versions[label],
                "observed_snapshot": report["snapshot_id"],
            }
        usage = provider_receipts(output)
        return label, task_id, rep, {
            "complete": True,
            "item": rows[task_id],
            "usage": usage,
            "report_dir": str(output),
        }

    jobs = [(label, task_id, rep) for rep in range(reps) for task_id in all_ids for label in versions]
    total_jobs = len(jobs)
    results = {}
    print(f"Running {total_jobs} frozen test shards ({len(all_ids)} tasks x {reps} reps x {len(versions)} versions) with {workers} workers", flush=True)
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as executor:
        work = [executor.submit(evaluate, label, task_id, rep) for label, task_id, rep in jobs]
        for future in as_completed(work):
            label, task_id, rep, result = future.result()
            done += 1
            results[f"{label}/{task_id}/r{rep}"] = result
            if result["complete"]:
                scores = result["item"].get("scores") or {}
                passed = int(bool(scores.get("task_completed_correctly", 0)))
                partial = float(scores.get("partial_credit", 0.0))
                print(
                    f"  [{done:3d}/{total_jobs}] {label:<8} {task_id:<42} r{rep} pass={passed} partial={partial:.3f}",
                    flush=True,
                )
            else:
                print(f"  [{done:3d}/{total_jobs}] {label:<8} {task_id:<42} r{rep} FAILED {result}", flush=True)

    complete = all(row["complete"] for row in results.values())
    summary = dict(
        wallace_base=launch.get("git_head", ""),
        snapshot_ids=versions,
        selected_is_seed=decision["selected_version"] == decision["root_id"],
        reps=reps,
        complete=complete,
        evolution=dict(
            run_id=decision["run_id"],
            reason=decision["reason"],
            selected_snapshot=decision["selected_version"],
            attempts=[
                dict(
                    attempt_id=item["attempt_id"],
                    terminal={
                        key: (item.get("terminal") or {}).get("event", {}).get(key) for key in ("status", "reason")
                    },
                )
                for item in decision["attempts"]
            ],
            known_tokens=decision["usage"]["known_tokens"],
            known_model_calls=decision["usage"]["known_calls"],
        ),
        evolution_usage=provider_receipts(source),
        shards=results,
    )
    if complete:
        variants = {}
        for label in versions:
            per_task_runs = {
                task_id: [results[f"{label}/{task_id}/r{rep}"]["item"] for rep in range(reps)]
                for task_id in all_ids
            }
            variants[label] = summarize_r4(per_task_runs, reps)
        summary["test_summary"] = variants

    (stage / "comparison.json").write_text(json.dumps(summary, indent=2) + "\n")
    if not complete:
        raise SystemExit("Comparison has incomplete shards")

    print(f"\n=== FINAL R={reps} FROZEN TEST SUMMARY ===", flush=True)
    for label, data in summary["test_summary"].items():
        print(
            f"  {label:<8} solved>={data['solved_threshold']}/{reps}: "
            f"{data['solved']}/{data['tasks']} ({data['solved_rate'] * 100:.1f}%) | "
            f"runs: {data['runs_passed']}/{data['total_runs']} ({data['run_pass_rate'] * 100:.1f}%) | "
            f"partial: {data['mean_partial_credit'] * 100:.2f}%",
            flush=True,
        )


if __name__ == "__main__":
    main()
