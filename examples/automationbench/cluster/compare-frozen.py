import json
import os
import subprocess
import sys

from dotenv import dotenv_values
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from pathlib import Path

from corsi.substrate.storage.snapshot_store import FileRules, SnapshotStore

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
all_ids = set(manifest["members"]["test"])
domains = sorted({task.split(".")[0] for task in all_ids})
logs = stage / "test-logs"
logs.mkdir(exist_ok=True)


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


def evaluate(label, domain):
    output = stage / f"{label}-test-{domain}"
    expected = {task for task in all_ids if task.startswith(domain + ".")}
    report = read_test(output) if output.is_dir() else None
    if report is None or not report.get("complete"):
        command = [sys.executable, "-u", "-B", "-m", "corsi", "evaluate", "--output", str(output), "--offline"]
        if (output / "reports" / "experiment.json").is_file():
            command.append("--resume")
        else:
            command.extend(["--config", str(stage / f"test-{domain}.yaml")])
            if label == "selected":
                command.extend(["--from-run", str(source), "--resources", "prompt,skill,tool,code,config"])
        with (logs / f"{label}-{domain}.log").open("a", encoding="utf-8") as log:
            process = subprocess.run(command, stdout=log, stderr=subprocess.STDOUT, check=False, env=os.environ)
        report = read_test(output)
        if process.returncode or report is None or not report.get("complete"):
            return label, domain, {"complete": False, "exit_code": process.returncode, "log": str(logs / f"{label}-{domain}.log")}
    rows = {
        item["task_id"]: dict(
            scores=item.get("scores"),
            status=item["status"],
            score_source=item.get("score_source"),
            failure_kind=item.get("failure_kind"),
        )
        for item in report["items"]
    }
    if report["snapshot_id"] != versions[label] or set(rows) != expected or report["planned"] != len(expected):
        return label, domain, {"complete": False, "reason": "Frozen snapshot or task set does not match", "expected_snapshot": versions[label], "observed_snapshot": report["snapshot_id"]}
    usage = provider_receipts(output)
    return label, domain, {"complete": True, "planned": report["planned"], "valid": report["valid"],
                           "failure_scored": report["failure_scored"], "metrics": report["metrics"],
                           "usage": usage, "items": rows, "report_dir": str(output)}


def preflight(label):
    output = stage / f"{label}-frozen-preflight"
    if not (output / "input" / "recipe.yaml").is_file():
        command = [
            sys.executable, "-u", "-B", "-m", "corsi", "prepare",
            "--config", str(stage / f"test-{domains[0]}.yaml"), "--output", str(output), "--offline",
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

results = {}
with ThreadPoolExecutor(max_workers=int(os.environ.get("TEST_WORKERS", "12"))) as executor:
    work = [executor.submit(evaluate, label, domain) for domain in domains for label in versions]
    for future in as_completed(work):
        label, domain, result = future.result()
        results[f"{label}/{domain}"] = result
        print(label, domain, "complete" if result["complete"] else result, flush=True)

complete = all(row["complete"] for row in results.values())
summary = dict(
    wallace_base="3bc393ea",
    snapshot_ids=versions,
    selected_is_seed=decision["selected_version"] == decision["root_id"],
    complete=complete,
    smoke_seen=manifest["test_seen_in_prior_smoke"],
    evolution=dict(
        run_id=decision["run_id"],
        reason=decision["reason"],
        selected_snapshot=decision["selected_version"],
        attempts=[
            dict(attempt_id=item["attempt_id"], terminal={
                key: (item.get("terminal") or {}).get("event", {}).get(key) for key in ("status", "reason")
            })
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
    first_time = all_ids - set(manifest["test_seen_in_prior_smoke"])
    for label in versions:
        merged = {}
        for domain in domains:
            merged.update(results[f"{label}/{domain}"]["items"])
        data = {}
        for split, ids in [("all_30", all_ids), ("first_time_29", first_time)]:
            scored = [merged[task]["scores"] for task in ids if merged[task]["scores"] is not None]
            data[split] = dict(
                planned=len(ids), scored=len(scored),
                valid=sum(merged[task]["status"] == "graded" for task in ids),
                failure_scored=sum(merged[task]["score_source"] == "failure" for task in ids),
                correct=sum(score["task_completed_correctly"] for score in scored),
                partial_credit=sum(score["partial_credit"] for score in scored) / len(ids),
            )
        variants[label] = data
    summary["test_summary"] = variants

(stage / "comparison.json").write_text(json.dumps(summary, indent=2) + "\n")
if not complete:
    raise SystemExit("Comparison has incomplete shards")
print(json.dumps(summary["test_summary"], indent=2))
